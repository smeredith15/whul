"""Where each league's benchmark history comes from.

``whul.benchmarks`` knows how a benchmark is arrived at; this knows which
function to call to get five seasons of one sport. The split matters because
the method must stay identical across sports -- the whole point of the 0-100
scale is that a 92 in tennis means what a 92 in the NFL means -- while the
sources differ wildly in shape, cost and reliability.

Every entry is lazy. Importing this must not import twenty source modules or
touch the network, so each source is a factory that binds its loader only when
that league is actually asked for.

``league`` is the key ``whul.scoring.schedule`` consults for excluded seasons
and for the earliest usable one. It is not always a benchmark group: tennis is
registered under ``Tennis`` because ATP and WTA share a calendar and so share
their COVID exclusions, but one pull produces two benchmarks, one per tour,
because each tour is normalized against its own history. ``produces`` names
those groups where they differ from ``league``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from typing import Callable

import pandas as pd


@dataclass(frozen=True)
class Source:
    """One benchmarkable slice of one league."""

    key: str
    league: str
    asset_type: str
    build: Callable[[], tuple[Callable, Callable]]
    #: League key in ``SCHEDULE_CHANGES`` whose schedule lengthening should lift
    #: these benchmarks. Set where history is shorter than the season being
    #: scored, so an 82-game past does not understate an 84-game present.
    scale_for: str | None = None
    #: The benchmark groups one pull produces, when they are not just
    #: ``league``. A tennis pull scores ATP and WTA in one pass and each is
    #: normalized against itself, so one source yields two groups.
    produces: tuple[str, ...] = ()
    #: Which season number to ask a source for on a given day, where that is
    #: not simply the calendar year. Set for the feeds that number a season by
    #: the year it ends in.
    seasons_for: Callable[[date], list[int]] | None = None
    #: Columns identifying one row, for a feed that serves only a window and
    #: forgets everything outside it. Set, the live pull writes each row down as
    #: it goes past and scores the union of everything it has ever seen, rather
    #: than whatever is in the window tonight. Empty for a feed that answers for
    #: a whole season, which is nearly all of them.
    accumulates: tuple[str, ...] = ()
    #: True when the live loader takes the rostered names as a second argument.
    #: A team league is far cheaper and far more complete pulled team by team
    #: than by walking dates -- eight requests instead of a season of them, and
    #: a team's own schedule cannot be short of its own games.
    roster_scoped: bool = False
    #: Where the *current* season comes from, when that is not where the
    #: history comes from. Tennis history is a static snapshot and the live feed
    #: is a rolling fortnight; neither can do the other's job.
    live: Callable[[], tuple[Callable, Callable]] | None = None
    #: True where the feed reports season to date and will not serve a date
    #: range. The share belonging to this league year is then recovered by
    #: subtracting a baseline taken when the year opened, and the calendar
    #: seasons the year spans are summed. See ``whul.store.baselines``.
    cumulative: bool = False
    #: Run over the scored, normalized rows before they are recorded, for a
    #: scorer that emits several rows per asset on purpose. MLB scores a player
    #: once as a batter and once as a pitcher -- the two are normalized against
    #: different benchmarks and only comparable afterwards -- and this folds
    #: them into the one row the standings hold. Its presence is also what tells
    #: the resolver that two rows for one name are the design rather than a
    #: collision.
    post_normalize: Callable | None = None
    #: True for the sports that run continuously, whose benchmark is drawn over
    #: the league year's own August-to-July window rather than over calendar
    #: seasons (PROJECT_PLAN 2.3). Their ``build`` returns an event-level scorer
    #: -- one dated row per match, tournament or race -- instead of a season one.
    windowed: bool = False
    #: True where the source has already decided which league year every row
    #: belongs to, so ``_pull`` must not filter by date afterwards.
    #:
    #: International soccer is the case. It assigns a whole tournament to the
    #: year it began in -- the 2027 Women's World Cup finishes twelve days
    #: after the year ends and belongs to it entirely -- and it returns the
    #: whole history so each competition's shape can be read off an edition
    #: that was played. A date cutoff undoes both: it strips the history the
    #: shapes come from, and it would cut a tournament off at the year's end,
    #: which is the one thing the block rule exists to prevent.
    dated_by_source: bool = False
    #: How many seasons this league's pool wants, where the usual five is
    #: wrong. A property of the league, not of the run: international football
    #: needs eight because five holds one World Cup and either one continental
    #: championship or two depending where it starts. Kept here so a person
    #: dispatching a recompute does not have to remember it -- the workflow
    #: default was eight for everything, and a club soccer pool drawn over
    #: eight years reaches back past the pandemic seasons.
    benchmark_seasons: int | None = None
    #: Rough confidence in the source, shown by ``benchmarks list`` so the
    #: easiest leagues can be frozen first and the shaky ones chased separately.
    reliability: str = "unverified"
    note: str = ""


def _nfl_players():
    from whul.scoring import nfl
    from whul.sources import nflverse

    return (
        lambda seasons: nflverse.load_player_stats(seasons),
        lambda raw: nfl.score_players(raw, postseason=False),
    )


def _nfl_players_live():
    """The same weekly file, with January paid.

    The benchmark is drawn from regular seasons only, and the live source was
    built from the benchmark's own builder -- so the playoffs were scored as
    nothing for every NFL player, although the Scoring page promised them 10%
    of a season. The file carries the POST weeks already; this only prices them.
    """
    from whul.scoring import nfl
    from whul.sources import nflverse

    return (
        lambda seasons: nflverse.load_player_stats(seasons),
        lambda raw: nfl.score_players(raw, postseason=True, pool=False),
    )


def _nfl_teams():
    from whul.scoring import nfl
    from whul.sources import nflverse

    # Two frames in, one out. The second is held in the closure rather than
    # stapled onto the first: the load/score contract is one frame wide, and
    # widening it for the three leagues that need it would complicate every
    # league that does not.
    held: dict[str, pd.DataFrame] = {}

    def load(seasons):
        held["teams"] = nflverse.load_teams(seasons)
        return nflverse.load_schedules(seasons)

    return load, lambda schedules: nfl.score_teams(schedules, held["teams"])


def _mlb_players():
    from whul.scoring import mlb
    from whul.sources import mlb as source

    def load(seasons):
        batters = source.load_batters(seasons).assign(_phase="bat")
        pitchers = source.load_pitchers(seasons).assign(_phase="pit")
        return pd.concat([batters, pitchers], ignore_index=True)

    def score(raw):
        return mlb.score_players(raw[raw["_phase"] == "bat"], raw[raw["_phase"] == "pit"])

    return load, score


def _mlb_two_way(scored):
    """Fold a two-way player's batting and pitching rows into one.

    Only after normalization: raw batting and pitching points are not
    comparable, so the primary role is whichever scored higher on the 0-100
    scale and the secondary contributes half.
    """
    from whul.scoring import mlb

    return mlb.combine_two_way(scored)


def _league_year_seasons(as_of: date) -> list[int]:
    """Both calendar seasons a league year touches, up to today.

    A league year opening in August covers the tail of one season and the front
    of the next. Asking only for the calendar year would, from January, drop
    everything a player did in the autumn -- silently, because a full season of
    the new year is a perfectly plausible-looking answer.
    """
    from whul.config.league import SEASON

    return sorted({SEASON.start.year, as_of.year})


def _mlb_players_live():
    """The season since the league year opened, not the whole season.

    The benchmark is drawn from whole seasons and the live figures were whole
    seasons too, which looked consistent and was not: four months of every
    player's total were earned before anyone drafted him.
    """
    from whul.config.league import SEASON, season_start
    from whul.scoring import mlb
    from whul.scoring.postseason import RULES, apply_bonus
    from whul.sources import mlb as source

    def load(seasons, names=()):
        # The window only applies to the season the league year opened inside.
        # A season that begins *within* the league year is wholly inside it, so
        # asking for it from 15 August would cut off its April.
        #
        # ``names`` are the rostered players. Their counting lines are rebuilt
        # from their game logs, which name every game and the day it was
        # played; the date-range totals were found running days behind.
        opened = SEASON.start.year
        frames = []
        for year in seasons:
            since = season_start("MLB") if year == opened else None
            frames.append(source.load_batters([year], since=since, names=names)
                          .assign(_phase="bat"))
            frames.append(source.load_pitchers([year], since=since, names=names)
                          .assign(_phase="pit"))
            if not _october_is_possible(year):
                continue
            # How many games each club has played in it, which is what a
            # postseason rate is taken over. A schedule that cannot be read
            # leaves the count blank, and the rate falls back to his own
            # appearances rather than stopping the run.
            try:
                clubs = source.club_postseason_games(source.load_schedule([year]))
            except Exception:  # noqa: BLE001 -- a denominator must not stop scoring
                clubs = {}
            # October, asked for separately because the endpoint answers for
            # one game type at a time, and checked before it is used: it
            # ignores a gameType it does not understand and returns the whole
            # year, which paid as a postseason rate is the largest
            # overstatement this system can produce. See
            # `_check_postseason_applied`.
            for pull, role in ((source.load_batters, "bat"),
                               (source.load_pitchers, "pit")):
                october = pull([year], postseason=True)
                if october is not None and not october.empty:
                    team = (october["team"] if "team" in october.columns
                            else pd.Series("", index=october.index))
                    frames.append(october.assign(
                        _phase=role, _season_phase="post",
                        _club_games=team.fillna("").astype(str).map(clubs)))
        frames = [f for f in frames if f is not None and not f.empty]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def score(raw):
        phase = (raw["_season_phase"] if "_season_phase" in raw.columns
                 else pd.Series("reg", index=raw.index)).fillna("reg")

        def scored_for(want):
            part = raw[phase == want]
            if part.empty:
                return None
            return mlb.score_players(part[part["_phase"] == "bat"],
                                     part[part["_phase"] == "pit"])

        scored = scored_for("reg")
        if scored is None or scored.empty:
            return scored
        # Both stretches at what the benchmark prices them at, and October at
        # what it prices October at. A batter's whole total is counting
        # production, so the whole of it carries the weight -- there is no
        # one-off in it to hold back.
        #
        # The player benchmark is drawn from plain calendar seasons rather than
        # bisected contract years, and takes the weighting just the same: the
        # multipliers reconcile to one season by construction, so a weighted
        # window lifted to a full one lands on either bar.
        scored = _at_contract_weight(scored, mlb)
        october = scored_for("post")
        if october is not None and not october.empty:
            october = _at_contract_weight(october, mlb)
        scored = mlb.with_october(scored, october)
        scored = _with_club_october(scored, raw[phase == "post"])

        # Held until the World Series is over, not paid through October: a rate
        # off one playoff game projects a whole share of a season, and a second
        # game without production lowers it. `apply_bonus` decides that; what
        # matters here is the order. The bonus joins the total *before*
        # proration, and proration rebuilds the total around the columns it
        # names -- so the postseason keeps the contract multiplier and never
        # takes the lift. A playoff run is not short of the month a league year
        # opening in August is short of, so nothing is owed it.
        scored = apply_bonus(scored, RULES["MLB"])
        return _prorated(scored, "MLB")

    return load, score


def _with_club_october(scored, october):
    """Each player's club's postseason games, beside his own.

    Matched on the player and the season -- his batting and pitching are the
    same club's games. Blank where the October line named no club the schedule
    knows, and the rate is then taken over his own appearances.
    """
    from whul.scoring.base import resolve_num, resolve_str
    from whul.scoring.postseason import TEAM_GAMES_COLUMN

    out = scored.copy()
    if october is None or october.empty or "_club_games" not in october.columns:
        return out
    # Named as the scorer names him, which is not how the feed does.
    known = pd.DataFrame({
        "season": resolve_num(october, ["season", "Season"]).to_numpy(),
        "player": resolve_str(october, ["playername", "PlayerName", "player_name",
                                        "Name", "name", "player"]).to_numpy(),
        "_club_games": pd.to_numeric(october["_club_games"], errors="coerce"
                                     ).to_numpy(),
    }).dropna(subset=["_club_games"])
    if known.empty:
        return out
    known["season"] = known["season"].astype(int)
    clubs = known.groupby(["season", "player"])["_club_games"].max()
    where = pd.MultiIndex.from_frame(out[["season", "player"]])
    out[TEAM_GAMES_COLUMN] = clubs.reindex(where).to_numpy()
    return out


def _at_contract_weight(scored, mlb):
    """One frame's points, at what the benchmark prices their season at."""
    out = scored.copy()
    weight = mlb.contract_weight(out["season"])
    for column in ("role_points", "total_points"):
        if column in out.columns:
            out[column] = out[column] * weight
    return out


#: The earliest a postseason line can exist, as a day of September. The wild
#: card round opens in the last days of the month; this is a fortnight early
#: on purpose, because asking too soon costs four empty requests a group and
#: asking too late loses a round nobody would notice was missing.
OCTOBER_FROM = (9, 15)


def _october_is_possible(season: int) -> bool:
    """Whether a season could have played a postseason game by now.

    A cumulative feed catches up, so a gate that opens late self-heals on the
    next night; one that never opens does not. It is asked per season because
    a league year holds two, and the second one's October falls outside it.
    """
    from datetime import date

    return date.today() >= date(int(season), *OCTOBER_FROM)


def _prorated(scored, league: str, columns: list[str] | None = None):
    """Lift a shortened league year's counting production to a full season.

    The benchmark is drawn from whole seasons; this league year covers about
    133 games of 162. Without this a player measured against that bar finishes
    around 80 of a possible 100 however well he plays, and every baseball pick
    sits below every other league's for a structural reason nobody could see in
    the standings.

    The benchmark itself is left alone deliberately. It is frozen, the
    standings point at it, and correcting a one-season window by editing the
    scale would mean a new version and a re-scored season for something that is
    not a property of the scale at all.
    """
    from whul.config.league import SEASON
    from whul.scoring import proration

    rule = proration.built_in_rule(league, SEASON.label)
    if rule is None or scored is None or scored.empty:
        return scored
    # Players are counting production end to end, so the whole role total
    # scales. Teams are not: a division title and a playoff run happen once
    # however long the window is, so only the components that grow with games
    # played are named here and the rest are rebuilt around them.
    return proration.prorate(scored, rule, columns=columns or ["role_points"])


def _mlb_teams():
    """Whole contract years, for the benchmark.

    The divisions are fetched alongside the schedule because a division title
    is worth five points and cannot be read off a schedule -- a schedule says
    who a club played, not who it was competing with for a title. Missing them
    would not fail: it would quietly set the bar five points low for every club
    that won one, which is exactly the kind of scale error a frozen benchmark
    then carries all season. So it is checked rather than defaulted.
    """
    from whul.scoring import mlb
    from whul.sources import mlb as source

    held: dict[str, object] = {}

    # The contract engine pairs consecutive seasons, so each scored season needs
    # the one after it to exist in the frame.
    def load(seasons):
        wanted = sorted(set(seasons) | {max(seasons) + 1})
        held["divisions"] = source.load_divisions(wanted)
        return source.load_schedule(wanted)

    def score(raw):
        divisions = held.get("divisions")
        if divisions is None or getattr(divisions, "empty", True):
            raise RuntimeError(
                "MLB divisions could not be read, and a division title is worth "
                "5 points. Computing the benchmark without them would set the "
                "bar low for every club that won one, and the frozen scale would "
                "carry that all season. Check statsapi.mlb.com/api/v1/teams."
            )
        return mlb.score_teams(raw, divisions=divisions)

    return load, score


def _mlb_teams_live():
    """The contract year that is running, scored on the half that has been played.

    The 2026-27 contract year is post-break 2026 plus pre-break 2027. Asking for
    both and joining them the way a benchmark does drops every team, because
    nobody has played 2027 -- which the report then states as "no results yet
    for this season", in September, mid-pennant-race.
    """
    from whul.scoring import mlb
    from whul.sources import mlb as source

    held: dict[str, object] = {}

    # Whether a club's season is over is a question about the whole season --
    # who won the division, who reached the postseason -- and the scorer only
    # sees the league year's window of it. So it is answered here, off the
    # full schedule, before the window is cut.
    def load(seasons):
        schedule = source.load_schedule(seasons)
        try:
            divisions = source.load_divisions(seasons)
        except Exception as exc:  # noqa: BLE001 -- the series still answer
            print(f"  mlb: divisions not read ({type(exc).__name__}: {exc}); "
                  f"a club that missed the postseason cannot be told so", flush=True)
            divisions = None
        held["status"] = mlb.team_status(schedule, divisions)
        return schedule

    def score(raw):
        status = held.get("status")
        out = _prorated(
            mlb.score_teams(raw, partial=True, status=status), "MLB",
            columns=list(mlb.WINDOW_COUNTING),
        )
        if status is None or getattr(status, "empty", True) or out.empty:
            return out
        over = {(int(s), str(t)): int(v) for s, t, v in zip(
            status["season"], status["team"], status["season_over"])}
        # Only the season the window belongs to: a club whose 2026 is over
        # has not finished 2027, and next year's rows must not inherit it.
        keys = list(zip(pd.to_numeric(out["season"], errors="coerce").fillna(0),
                        out["team"]))
        out["season_over"] = [over.get((int(s), str(t)), 0) for s, t in keys]
        if "titles_settled" in status.columns:
            settled = {(int(s), str(t)): int(v) for s, t, v in zip(
                status["season"], status["team"], status["titles_settled"])}
            out["titles_settled"] = [settled.get((int(s), str(t)), 0) for s, t in keys]
        return out

    return load, score


def _nba_players():
    from whul.scoring import nba
    from whul.sources import espn

    return (
        lambda seasons: espn.load_nba_player_box(seasons),
        lambda raw: nba.score_players(raw, postseason=False),
    )


def _nba_players_live():
    """The same box scores, with the playoffs paid.

    The date walk already runs to the end of June and every box carries its
    season type; built from the benchmark's own builder, the live source threw
    the playoffs away with the benchmark's regular-season rule.
    """
    from whul.scoring import nba
    from whul.sources import espn

    return (
        lambda seasons: espn.load_nba_player_box(seasons),
        lambda raw: nba.score_players(raw, postseason=True, pool=False),
    )


def _nba_teams():
    """Results from ESPN, not hoopR.

    The hoopR archive stops at 2023, so a five-season pull reaching 2024 and
    2025 raised on a missing file and lost every NBA team -- which is why
    coverage kept saying to run a command that could not work. ESPN's
    scoreboard carries the same columns the scorer resolves, including the
    season type that separates the regular season from the play-in, the
    playoffs and the In-Season Tournament.
    """
    from whul.scoring import nba
    from whul.sources import espn

    return lambda seasons: espn.load_team_results("nba", seasons), nba.score_teams


def _nhl_players():
    from whul.scoring import nhl
    from whul.sources import nhl as source

    # The standings are held in the closure the way the NFL team meta is: the
    # load/score contract is one frame wide. They cost one request a run, are
    # already fetched for the division title on the team side, and change no
    # score -- they carry how many games each club has played, which is what a
    # games-played figure needs beside it to mean anything.
    held: dict[str, pd.DataFrame] = {}

    def load(seasons):
        try:
            held["standings"] = source.load_divisions(seasons)
        except Exception:  # noqa: BLE001 -- a heading must not stop the scoring
            held["standings"] = pd.DataFrame()
        return source.load_skaters(seasons, source.GAME_TYPE_REGULAR)

    return load, lambda skaters: nhl.score_skaters(
        skaters, held.get("standings"))


def _nhl_players_live():
    """The regular season and the playoffs, each its own request.

    The skater endpoint answers for one game type at a time, and the live
    source was the benchmark's builder, which asks for the regular season
    alone -- so no NHL player was ever paid for a playoff run. The playoff
    pull is asked for from April, when there can be one to find.
    """
    from whul.scoring import nhl
    from whul.sources import nhl as source

    held: dict[str, pd.DataFrame] = {}

    def load(seasons):
        try:
            held["standings"] = source.load_divisions(seasons)
        except Exception:  # noqa: BLE001 -- a heading must not stop the scoring
            held["standings"] = pd.DataFrame()
        regular = source.load_skaters(seasons, source.GAME_TYPE_REGULAR)
        frames = [regular.assign(_phase="reg")] if not regular.empty else []
        asked = [s for s in seasons if _nhl_playoffs_possible(s)]
        if asked:
            playoffs = source.load_skaters(asked, source.GAME_TYPE_PLAYOFFS)
            if playoffs is not None and not playoffs.empty:
                frames.append(playoffs.assign(_phase="post"))
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    return load, lambda raw: nhl.score_skater_phases(
        raw, held.get("standings"), postseason=True, pool=False)


#: The earliest an NHL playoff line can exist: the first round opens in the
#: second half of April. Asked for from the first, so a feed that catches up a
#: day late is still caught.
NHL_PLAYOFFS_FROM = (4, 1)


def _nhl_playoffs_possible(season: int) -> bool:
    """Whether a season labelled ``season`` could have a playoff game by now.

    NHL seasons are named for the year they end in, so 2027's playoffs are in
    April 2027. Before that the request can only come back empty.
    """
    return date.today() >= date(int(season), *NHL_PLAYOFFS_FROM)


def _nhl_teams(strict: bool = True):
    """Season summaries, plus the standings a division title is read from.

    The divisions are fetched alongside the summaries for the same reason MLB's
    are: a title is worth ten points and cannot be read off a club's own
    totals. Missing them would not fail -- it would quietly set the bar ten
    points low for every club that won one, and a frozen benchmark then carries
    that all season. So it is checked rather than defaulted.

    ``strict=False`` is the live source, which scores the clubs without them
    and says so. A title is not awarded until every club in the division has
    played its schedule, so through a season nothing is lost by a night
    without standings -- and refusing cost every rostered NHL club its score
    for as long as the standings could not be read.
    """
    from whul.scoring import nhl
    from whul.sources import nhl as source

    held: dict[str, pd.DataFrame] = {}

    def load(seasons):
        held["playoffs"] = source.load_teams(seasons, source.GAME_TYPE_PLAYOFFS)
        held["divisions"] = source.load_divisions(seasons)
        return source.load_teams(seasons, source.GAME_TYPE_REGULAR)

    def score(regular):
        divisions = held.get("divisions")
        if (divisions is None or getattr(divisions, "empty", True)) and not strict:
            FINDINGS.append(
                "NHL standings could not be read, so the clubs are scored "
                "without divisions tonight: no division title is awarded until "
                "they are")
            return nhl.score_teams(regular, held["playoffs"], divisions=None)
        if divisions is None or getattr(divisions, "empty", True):
            raise RuntimeError(
                "NHL divisions could not be read, and a division title is worth "
                f"{nhl.PTS_DIV_CHAMP:.0f} points. Computing the benchmark "
                "without them would set the bar low for every club that won "
                "one, and the frozen scale would carry that all season. Check "
                "api-web.nhle.com/v1/standings-season."
            )
        return nhl.score_teams(regular, held["playoffs"], divisions=divisions)

    return load, score


def _ncaa_score(category: str):
    from whul.scoring.ncaa import SCORERS

    def score(raw):
        # Whatever the feed returned is the division: the NCAA API states it in
        # the URL and ESPN is asked for it by group, so there is nothing here to
        # filter out that the request did not already exclude.
        eligible = set(raw["home_team"]) | set(raw["away_team"])
        return SCORERS[category](raw, eligible)

    return score


def _ncaa(key: str, category: str):
    """Every team in the division, from ESPN's own team schedules.

    The same feed and rows live scoring reads, so the scale and what is
    measured against it see the same games labelled the same way. The NCAA's
    own API, which this used to read, calls every game regular season and
    names no rounds -- a benchmark drawn from it held no playoff, no March
    Madness, no Regional and no conference title, and did not move when the
    scorer learned any of them (September 2026).
    """
    def build():
        from whul import brackets
        from whul.scoring.ncaa import SCORERS
        from whul.sources import espn

        held: dict = {}

        def load(seasons):
            rows = espn.load_division_schedules(key, seasons)
            held["eligible"] = set(rows.attrs.get("eligible", set()))
            # Every team's games are already here, so a bracket whose notes do
            # not name its rounds is placed without asking again.
            return brackets.place_rounds(key, rows, brackets.local_schedules(rows))

        def score(raw):
            # The division as ESPN listed it, not everyone its schedules name:
            # a lower-division opponent with two games must not join the pool.
            eligible = held.get("eligible") or (set(raw["home_team"])
                                                | set(raw["away_team"]))
            return SCORERS[category](raw, eligible)

        return load, score

    return build


def _ncaa_live(key: str, category: str):
    """The rostered teams' own schedules, from ESPN.

    Neither of the obvious sources works for a season in progress. The NCAA API
    serves fixtures without results -- every 2026 game comes back not completed
    with no score, while 2025 comes back final -- and that is a limit rather
    than a lag: the same date still had no scores a week later. ESPN's
    scoreboard has the results but caps at twenty-five events a request and
    ignores both ``limit`` and ``page``, so it returns the featured games; the
    big programs appear and a smaller fixture does not, which is the shape of
    mistake that scores a team short without saying so.

    A team's own schedule has neither problem. Eight rostered teams is eight
    requests, and no cap can hide a team's own game from it.
    """
    def build():
        from whul import brackets
        from whul.sources import espn

        held: dict = {}

        def load(seasons, names):
            rows = espn.load_rostered_schedules(key, seasons, names)
            if category == "NCAAF":
                # The whole of each rostered team's conference, for its
                # regular-season title: the rostered teams alone are not the
                # table. Read here, beside the pull, and handed to the scorer
                # rather than added to the rows, which are the rostered teams'
                # games and are kept as such night after night.
                try:
                    held["conferences"] = espn.conference_seasons(key, rows, names)
                except Exception as exc:  # noqa: BLE001 -- no title, said so
                    print(f"  {key}: the conferences could not be read "
                          f"({type(exc).__name__}); no regular-season title is "
                          f"decided tonight", flush=True)
                    held["conferences"] = pd.DataFrame()
            # A bracket whose notes do not name its rounds is worked out from
            # its games, so a bye there is still paid. Costs nothing where the
            # notes say.
            return brackets.place_rounds(
                key, rows, lambda season: brackets.espn_schedules(key, season))

        if category != "NCAAF":
            return load, _ncaa_score(category)

        def score(raw, as_of=None):
            from whul.ingest import _up_to
            from whul.scoring.ncaa import score_football

            eligible = set(raw["home_team"]) | set(raw["away_team"])
            # Never the rows themselves: they are the rostered teams', and a
            # team alone in its conference would top a table of one. Nothing
            # read is an empty table, which decides nothing.
            conferences = held.get("conferences")
            if conferences is None:
                conferences = pd.DataFrame()
            if as_of is not None and not conferences.empty:
                conferences = _up_to(conferences, as_of)
            return score_football(raw, eligible, conference_games=conferences,
                                  today=as_of)

        return load, score

    return build


def _intl_soccer():
    """National teams, from the martj42 ledgers.

    One pull for both genders and every competition: the ladder is what
    separates a World Cup from a Nations League, and it is applied to the whole
    history in one pass. Two benchmark groups come out, men's and women's, each
    normalized against itself.
    """
    def build():
        from whul.scoring import intl_soccer as scorer
        from whul.sources import intl_soccer as source

        return (
            # The store keeps what the top-ups past the ledgers found, since
            # Flashscore's week-wide window forgets it; see `_past_the_ledger`.
            lambda seasons, store=None: source.load_matches(seasons, store=store),
            scorer.score_teams,
        )

    return build


def _intl_seasons(as_of: date) -> list[int]:
    """The league year, which is what this source is keyed on.

    Not a calendar year and not a feed's season number: international football
    has neither. A match belongs to the league year its tournament began in,
    which `whul.sources.intl_soccer` decides, so the only thing to ask for is
    the year itself.
    """
    from whul.config.league import SEASON, league_year

    return [league_year(SEASON.start)]


@lru_cache(maxsize=None)
def _players_in(competition: str, seasons: tuple[int, ...],
                clubs: frozenset | None = None):
    """One competition's players, pulled at most once a run.

    The Champions League is played by clubs from four of the six leagues here,
    so computing those leagues separately would ask for it four times. Cached
    on the competition, the seasons and the clubs asked for, which between
    them are everything the requests depend on.

    ``clubs`` is the ESPN ids whose rosters are wanted; ``None`` is all of
    them. A league's own pull passes nothing, since every club in a league is
    by definition one of its clubs. A cup or a European competition passes
    the clubs our leagues are made of, and the rest are never fetched.

    Never raises and never returns None: a competition that cannot be read is
    one competition missing, said out loud, and the rest of the run continues.
    A cup that quietly returns nothing is the failure this file is written
    against, so an empty answer is reported for every competition rather than
    only for a league's own.
    """
    import pandas as pd

    from whul.sources import espn_soccer

    try:
        frame = espn_soccer.load_players(competition, list(seasons), clubs=clubs)
    except Exception as exc:  # noqa: BLE001 -- one request, not all
        print(f"  {competition}: could not pull "
              f"({type(exc).__name__}: {exc}); the rest continue", flush=True)
        return pd.DataFrame()
    if frame is None or frame.empty:
        print(f"  {competition}: no players returned across "
              f"{len(seasons)} season(s)", flush=True)
        return pd.DataFrame()
    return frame


def _soccer_players(only: tuple[str, ...] = ()):
    """Club soccer players, from ESPN team rosters.

    ``only`` names the categories to compute, for recomputing one league
    without walking the other five -- an MLS-only run is a few hundred requests
    where the full six are several thousand. Empty means all of them.

    FBref is gone rather than pending: it answers 403 to a datacenter address
    and to a laptop alike, and the nightly pull runs on GitHub Actions anyway.
    Its column names were what the scorer read, which is why it was chosen --
    and that turned out to be the wrong thing to choose on.

    ESPN answers from both. Three of its shapes were probed before this was
    written: league statistics is one request a league-season but carries no
    cards and no starts; match summaries carry everything at 380; the roster
    sits between at 21, with every figure the scoring needs except minutes,
    which it does not need -- starts is appearances minus substitute
    appearances, and that is the path the scorer already documents.

    Each league is normalized against itself, so a Premier League pick is
    measured against the Premier League rather than a pooled European field.
    """
    from whul.scoring import soccer

    wanted_leagues = ({c: k for c, k in PLAYER_LEAGUES.items() if c in only}
                      if only else dict(PLAYER_LEAGUES))

    def load(seasons):
        from whul.sources.espn import (
            DOMESTIC_CUPS, LEAGUE_PATHS, continental_for,
        )

        def pull(competition, clubs=None):
            return _players_in(competition, tuple(seasons), clubs)

        def club_key(frame):
            """What identifies a club across two competitions' requests.

            ESPN's club id, which is global and so survives the trip from a
            league's request to the Champions League's. The club name is the
            fallback for a feed that omits the id -- weaker, because a rename
            splits a club in two, but far better than the alternative of
            attributing a row to whichever league asked for it.
            """
            if "team_id" in frame.columns:
                return frame["team_id"].astype(str)
            return frame["team"].astype(str)

        def tagged(frame, category, competition):
            return frame.assign(
                league=category, competition_key=competition,
                competition=competition_label(competition))

        frames: list[pd.DataFrame] = []
        #: ESPN club id -> which of our leagues that club plays in. Built from
        #: the league pulls, and the only thing that may decide a row's league.
        club_league: dict[str, str] = {}

        # Pass one: each league itself. This is the only competition whose
        # entrants are by definition that league's clubs, so it is also where
        # the club -> league map comes from.
        for category, key in wanted_leagues.items():
            frame = pull(key)
            if frame.empty:
                print(f"  {key}: so {category} scores none", flush=True)
                continue
            _check_season_convention(key, frame)
            club_league.update(dict.fromkeys(club_key(frame), category))
            frames.append(tagged(frame, category, key))

        # Pass two: every other competition, attributed by the club a player
        # was listed under rather than by whose request fetched him.
        #
        # Stamping the asking league on the answer is what went wrong before:
        # the Premier League's request pulls 124 FA Cup clubs and 92 EFL Cup
        # ones, and every National League player in them entered the Premier
        # League's benchmark pool. Worse, the European competitions were pulled
        # once per league and deduplicated down to whichever ran first, so a
        # La Liga player's Champions League matches became a *separate*
        # Premier League player holding his European bonus -- a player on
        # nobody's roster, which is where the bonus went.
        others: list[str] = []
        for key in wanted_leagues.values():
            others += list(DOMESTIC_CUPS.get(key, ())) + list(continental_for(key))
        # Each competition once, however many leagues send clubs to it --
        # and only our clubs' rosters in it. The attribution below keeps a row
        # only if its club is in `club_league`, by the same global id, so a
        # roster for any other club was always fetched to be thrown away.
        # Passing the ids down means it is never fetched: 213 rosters and
        # ~300 more that 404, a night, on 2026-09-26.
        ours = frozenset(club_league)
        for competition in dict.fromkeys(others):
            if competition not in LEAGUE_PATHS:
                continue
            frame = pull(competition, ours)
            if frame.empty:
                continue
            belongs = club_key(frame).map(club_league)
            kept = frame[belongs.notna()].assign(league=belongs.dropna())
            dropped = frame[belongs.isna()]
            if not dropped.empty:
                # Not a complaint: a cup is full of clubs from below the top
                # flight, and a European competition is full of clubs from
                # leagues nobody here drafts from. Counted out loud because
                # "correctly ignored" and "silently lost" look the same -- and
                # named, because the two are told apart by whether a club you
                # recognise is in the list.
                names = sorted(dropped["team"].astype(str).unique())
                shown = ", ".join(names[:6])
                more = f", and {len(names) - 6} more" if len(names) > 6 else ""
                print(f"  {competition}: {len(kept):,} row(s) from our "
                      f"leagues' clubs, {len(dropped):,} from "
                      f"{len(names)} club(s) outside them ({shown}{more})",
                      flush=True)
            if kept.empty:
                continue
            frames.append(kept.assign(
                competition_key=competition,
                competition=competition_label(competition)))

        if not frames:
            return pd.DataFrame()
        rows = pd.concat(frames, ignore_index=True)
        # A player has one row per competition, which is the shape the scorer
        # folds. A duplicate *within* a competition would not be, and would
        # double a season -- so the club is part of the key, to keep a January
        # transfer's two halves apart rather than collapsing them.
        rows = rows.drop_duplicates(
            subset=[c for c in ("player", "season", "competition_key", "team_id")
                    if c in rows.columns])
        _report_competition_coverage(rows)
        return rows

    return load, lambda raw: soccer.score_players(raw, postseason=False)


#: What a pull wants the run to say, beyond what it printed.
#:
#: A loader has no way to reach the ingest report -- it is handed a list of
#: seasons and returns a frame -- so a finding it makes about the *shape* of
#: what came back could only ever be printed. That is where the domestic cups
#: went: every nightly run has said, in a grid ten thousand lines into a log,
#: that the League Cup returned squads and not one appearance among them, and
#: nobody reads a log that says nothing is wrong on the nights nothing is.
#:
#: Drained by `whul.ingest._pull` immediately after the fetch it belongs to, so
#: one source's finding cannot be reported against the next.
FINDINGS: list[str] = []


def take_findings() -> list[str]:
    """Everything a pull asked to have said, and clear it."""
    said, FINDINGS[:] = list(FINDINGS), []
    return said


def _report_competition_coverage(rows: pd.DataFrame) -> None:
    """How many rows each league got from each competition, before scoring.

    The one number that says whether a competition arrived. A benchmark that
    comes back bit-identical to the one before it has either found nothing new
    or lost what it found, and those read the same from the outside -- so the
    counts are printed where a reader can see which.
    """
    if rows.empty or "competition_key" not in rows.columns:
        return
    counted = rows.assign(
        _played=pd.to_numeric(rows.get("matches"), errors="coerce").fillna(0) > 0)
    grid = (counted.pivot_table(index="league", columns="competition_key",
                                values="player", aggfunc="size", fill_value=0)
            .astype(int))
    played = (counted[counted["_played"]]
              .pivot_table(index="league", columns="competition_key",
                           values="player", aggfunc="size", fill_value=0)
              .reindex(index=grid.index, columns=grid.columns, fill_value=0)
              .astype(int))

    # Rows and, in brackets, how many of them record an appearance. The second
    # number is the one that matters: ESPN returns a club's whole squad for a
    # competition and fills the statistics in only where they exist, so a cup
    # can hand back a full roster of zeroes. That folds into each player's
    # season adding nothing and creating nobody new -- a competition which
    # arrives, is counted, and moves no benchmark by a hundredth.
    print("\n  rows by league and competition, (with an appearance):", flush=True)
    width = max(max((len(str(c)) for c in grid.columns), default=8), 12)
    header = "  ".join(f"{str(c):>{width}}" for c in grid.columns)
    print(f"    {'':<16}{header}", flush=True)
    for league in grid.index:
        cells = "  ".join(f"{grid.loc[league, c]:>6} ({played.loc[league, c]:>4})"
                          for c in grid.columns)
        print(f"    {str(league):<16}{cells}", flush=True)

    silent = [(str(league), str(c))
              for league in grid.index for c in grid.columns
              if grid.loc[league, c] and not played.loc[league, c]]
    for league, competition in silent:
        print(f"    {competition} returned {grid.loc[league, competition]:,} "
              f"{league} row(s) and not one appearance among them, so it adds "
              f"nothing to any total", flush=True)
    print(flush=True)

    # The competitions nobody asked about and nobody got. A domestic cup is
    # counted in full -- it is not a bonus -- so one that answers with nothing
    # is points missing from a total, not a competition that was quiet.
    absent = sorted({str(c) for c in grid.columns
                     if not int(played[c].sum())})
    if absent:
        FINDINGS.append(
            f"{len(absent)} competition(s) returned squads and not one "
            f"appearance among them ({', '.join(absent)}), so they add nothing "
            f"to any player's total. `whul probe-squad --competition "
            f"{absent[0]}` says whether the feed is refusing or has no "
            f"statistics to give"
        )


def _fotmob_players(only: tuple[str, ...] = (), live: bool = False):
    """Club soccer players, match by match, from FotMob.

    The second version of the scoring (``docs/PROJECT_PLAN.md`` section 2.8)
    prices every match a player plays -- tackles, chances created, the xG of
    each goal, a rating -- and ESPN keeps none of that. FotMob keeps all of it
    for every league, cup and European competition here, back to 2021-22.

    One walk through the days covers every competition at once: each day's
    list of matches is one request (none, once the day is settled and kept),
    and each finished match one more (none, once read). A club's cup and
    European lines are kept only for clubs that played in one of our leagues
    that season, and are filed under that league -- the rule the ESPN pull
    learned the hard way (see ``_soccer_players``).

    ``live`` scores the league year so far with European football as a bonus,
    and each rostered player at the position the league holds for him (the
    position on his stored line); otherwise whole seasons, domestic only, for a
    benchmark. A walk FotMob stops answering raises, so the night's soccer is
    carried forward rather than scored short.
    """
    from whul.scoring import soccer
    from whul.sources import espn, fotmob

    known = {**PLAYER_LEAGUES, **BENCHMARK_ONLY_PLAYER_LEAGUES}
    wanted = ({c: k for c, k in known.items() if c in only}
              if only else dict(PLAYER_LEAGUES))

    def competitions() -> tuple[str, ...]:
        # A benchmark is domestic football alone, so its walk does not read
        # the European nights it would only throw away -- about 400 matches a
        # season.
        keys: list[str] = []
        for key in wanted.values():
            keys += [key, *espn.DOMESTIC_CUPS.get(key, ()),
                     *(espn.continental_for(key) if live else ())]
        return tuple(k for k in dict.fromkeys(keys) if k in fotmob.COMPETITIONS)

    def spans(seasons) -> list[tuple[date, date]]:
        """The days each season asked for lies across, ours (labelled by the
        year a European season ends in, MLS by its own year)."""
        from whul.soccer_study import span

        out = set()
        for label in seasons:
            for key in wanted.values():
                start_year = label if key in fotmob.CALENDAR_YEAR else label - 1
                out.add(span(key, int(start_year)))
        return _merged(sorted(out))

    def load(seasons, store=None):
        from whul import clock
        from whul.config.league import SEASON, season_start

        client = fotmob.Client()
        today = clock.today()
        keys = competitions()
        windows = ([(min(season_start(c) for c in wanted), min(today, SEASON.end))]
                   if live else spans(seasons))
        lines, problems = [], []
        for start, end in windows:
            found = fotmob.walk(client, start, end, keys, today)
            lines += found.lines
            if found.unread_days or found.unread_matches:
                problems.append(
                    f"{len(found.unread_days)} day(s) and {len(found.unread_matches)} "
                    f"match(es) between {start} and {end} could not be read")
            if found.stopped:
                raise RuntimeError(
                    f"FotMob stopped answering after {client.sent} request(s), "
                    f"{found.matches} match(es) read between {start} and {end}; "
                    f"nothing is scored from a partial walk. Last answer: "
                    f"{client.last_failure or 'none recorded'}")
        for said in problems:
            FINDINGS.append(f"FotMob: {said}; they are read on the next run")
        # What each competition was taken to be, so one filed wrongly is seen
        # in the log rather than found in a benchmark.
        for key in keys:
            print(f"  FotMob {key}: {', '.join(sorted(fotmob.MATCHED.get(key, ()))) or 'none'}",
                  flush=True)
        if not lines:
            return pd.DataFrame()
        frame = pd.DataFrame(lines)
        # One line per player per match, however many windows reached it.
        frame = frame.drop_duplicates(subset=["match_id", "player_id"])
        frame["goal_xg"] = [json.dumps(v or []) for v in frame["goal_xg"]]
        # Which of our leagues each club played in, season by season, from the
        # leagues' own matches -- the only thing that may decide a row's league.
        category = {key: name for name, key in wanted.items()}
        own = frame[frame["competition_key"].isin(category)]
        # MLS and its cups run inside a calendar year; everything else is
        # named for the year it ends in.
        calendar = {k for league in fotmob.CALENDAR_YEAR
                    for k in (league, *espn.DOMESTIC_CUPS.get(league, ()),
                              *espn.continental_for(league))}
        season_of = soccer.season_for(frame["date"], frame["competition_key"].map(
            lambda k: "MLS" if k in calendar else ""))
        frame["season"] = season_of
        club_league = {
            (int(s), str(t)): category[k]
            for s, t, k in zip(season_of[own.index], own["team_id"], own["competition_key"])
        }
        frame["league"] = [club_league.get((int(s), str(t)))
                           for s, t in zip(frame["season"], frame["team_id"])]
        frame = frame[frame["league"].notna()].copy()
        frame["competition"] = [
            category[k] if k in category
            else f"{category[k[:-9]]} playoffs" if k.endswith("_playoffs") and k[:-9] in category
            else competition_label(k)
            for k in frame["competition_key"]]
        if live:
            # Each league counts from its own opening, as every other source
            # does: MLS's league year begins in 2027.
            # A cup tie before a league's own opening counts when it is
            # inside the league year and the same club season (counts_from).
            opens = {name: soccer.counts_from(name) for name in wanted}
            days = pd.to_datetime(frame["date"], errors="coerce")
            frame = frame[[pd.isna(d) or d.date() >= opens[lg]
                           for d, lg in zip(days, frame["league"])]].copy()
            if store is not None:
                frame["roster_position"] = _roster_positions(store, frame)
        else:
            frame = frame[frame["season"].isin([int(s) for s in seasons])].copy()
            frame = _apart_from_the_playoffs(frame, category)
        return frame.reset_index(drop=True)

    return load, (lambda raw, as_of=None: soccer.score_match_lines(
        raw, postseason=live, as_of=as_of))


def _merged(windows: list[tuple[date, date]]) -> list[tuple[date, date]]:
    """Date windows with every overlap folded into one.

    A European season runs mid-July to mid-June and an MLS one February to
    mid-December, so a pull of both walked most of every year twice -- and
    read every match in it twice. The benchmark from that run had each club
    soccer player's season close to doubled: Cole Palmer's 2024 at 764.4
    against 432.5.
    """
    out: list[tuple[date, date]] = []
    for start, end in sorted(windows):
        if out and start <= out[-1][1] + timedelta(days=1):
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _apart_from_the_playoffs(frame: pd.DataFrame, category: dict) -> pd.DataFrame:
    """MLS and NWSL playoff matches, filed apart from the league they are in.

    FotMob keeps a calendar-year league's playoffs under the league itself, and
    a playoff run is not in a benchmark: it is paid as a bonus on top
    (``whul.scoring.soccer._fold_competitions``). Nothing on a line says which
    round a match was, so the clubs say: every club plays the same number of
    league matches, and the clubs that miss the playoffs play no more, so the
    count most clubs share is the regular season's. A club's matches beyond
    it, in date order, are its playoffs.

    Only for a finished season, which is all a benchmark reads: in a season
    still being played the clubs have not all played the same number yet.
    """
    from whul.sources import fotmob

    out = frame.copy()
    for key in fotmob.CALENDAR_YEAR:
        mine = out["competition_key"] == key
        for season in sorted(set(out.loc[mine, "season"])):
            matches = (out[mine & (out["season"] == season)]
                       [["match_id", "date", "team_id"]].drop_duplicates())
            if matches.empty:
                continue
            matches = matches.sort_values(["team_id", "date", "match_id"])
            matches["_nth"] = matches.groupby("team_id").cumcount() + 1
            played = matches.groupby("team_id")["match_id"].count()
            counts = played.value_counts()
            # The count most clubs share; on a tie, the smaller.
            regular = int(min(c for c, n in counts.items() if n == counts.max()))
            playoff_ids = set(matches.loc[matches["_nth"] > regular, "match_id"])
            after = mine & (out["season"] == season) & out["match_id"].isin(playoff_ids)
            out.loc[after, "competition_key"] = f"{key}_playoffs"
            out.loc[after, "competition"] = f"{category.get(key, key.upper())} playoffs"
    return out


def _roster_positions(store, frame: pd.DataFrame) -> list[str]:
    """The position the league holds for each rostered player a line names.

    It is the one on his stored line -- where the league has scored him all
    season -- matched by name within his league. A line naming nobody rostered
    gets nothing, and FotMob's own position stands.
    """
    from whul.resolve import normalize_name

    held = store.query(
        "SELECT a.display_name, a.league, r.stats FROM assets a "
        "JOIN raw_stats r ON r.asset_id = a.asset_id "
        "WHERE a.asset_type = 'Player' AND r.as_of = ("
        "SELECT MAX(as_of) FROM raw_stats r2 WHERE r2.asset_id = a.asset_id)")
    positions: dict[tuple[str, str], str] = {}
    for row in held.itertuples():
        try:
            line = json.loads(row.stats)
        except (TypeError, ValueError):
            continue
        position = str(line.get("position") or "").upper()[:1]
        if position in ("D", "M", "F"):
            positions[(str(row.league), normalize_name(row.display_name))] = position
    return [positions.get((str(lg), normalize_name(name)), "")
            for lg, name in zip(frame["league"], frame["player"])]


def _soccer_players_live(only: tuple[str, ...] = ()):
    """The same pull, with European competition credited on top.

    The benchmark path above leaves the bonus off, so the pool is domestic
    football alone; this one puts it back. The two differ by exactly the term
    that must not be in the pool, which is the only way they can be checked
    against each other.
    """
    from whul.scoring import soccer

    load, _ = _soccer_players(only=only)
    # `as_of` is taken so that `_scored_on` passes the day being scored:
    # the European bonus is held until its competition finishes, and that
    # is a question about a date.
    return load, lambda raw, as_of=None: soccer.score_players(
        raw, postseason=True, as_of=as_of)


#: What a competition is called, for the classifier that decides whether it is
#: paid or counted. The keys are ESPN's; the labels are ordinary English,
#: because `whul.scoring.competition` reads names rather than keys.
COMPETITION_LABELS = {
    "ucl": "UEFA Champions League", "uel": "UEFA Europa League",
    "uecl": "UEFA Europa Conference League",
    "facup": "FA Cup", "efl_cup": "EFL Cup", "copadelrey": "Copa del Rey",
    "dfbpokal": "DFB-Pokal", "coppaitalia": "Coppa Italia",
    "coupedefrance": "Coupe de France", "usopencup": "US Open Cup",
    "concacafchampions": "CONCACAF Champions Cup",
}


def competition_label(key: str) -> str:
    """ESPN's key as the name the classifier reads. A league keeps its own."""
    return COMPETITION_LABELS.get(key, SOCCER_CATEGORIES.get(key, key))


#: Which ESPN league key serves each scored club-soccer category. Declared
#: rather than inverted from SOCCER_CATEGORIES so a league can be left out
#: deliberately -- the NWSL has no rostered players.
PLAYER_LEAGUES = {
    "Premier League": "epl", "La Liga": "laliga", "Serie A": "seriea",
    "Bundesliga": "bundesliga", "Ligue 1": "ligue1", "MLS": "mls",
}
#: Leagues whose players can be benchmarked but are not rostered, and so are
#: not in the nightly soccer-players pull.
BENCHMARK_ONLY_PLAYER_LEAGUES = {"NWSL": "nwsl"}


def _check_season_convention(key: str, frame) -> None:
    """Say whether the feed answered with the season we meant.

    ESPN names a soccer season for the year it starts and we name it for the
    year it ends, so every European league is translated on the way out. This
    reads the label back and checks the translation landed.

    The first version of this accepted a label beginning with either the year
    asked for or the year before it -- which accepts both conventions and so
    detects neither. It passed silently on the very shift it was written to
    find, and the only reason the shift was visible at all is that this
    function also prints the labels. It prints them still.

    Reported, not raised. A label ESPN stops sending is not a reason to lose a
    league.
    """
    from whul.sources.espn_soccer import roster_season, season_matches

    if "season_said" not in frame.columns or "season" not in frame.columns:
        return
    pairs = sorted({(int(a), str(b)) for a, b in
                    zip(frame["season"], frame["season_said"]) if str(b)})
    if not pairs:
        print(f"  {key}: the feed did not say which season it answered with, so "
              f"the year could be off by one with nothing to show it", flush=True)
        return

    for ours, said in pairs[:3]:
        print(f"  {key}: our {ours} -> asked {roster_season(key, ours)}, "
              f"feed says {said}", flush=True)
    wrong = [f"our {o} got {s}" for o, s in pairs if not season_matches(key, o, s)]
    if wrong:
        print(f"  {key}: !! the feed answered with a different season than the "
              f"one meant ({'; '.join(wrong[:3])}). Every figure would be from "
              f"the wrong year, and every one of them a real footballer's real "
              f"season.", flush=True)


def _uefa_season(season: int) -> str:
    """The UEFA season a domestic one earns a place in.

    A campaign labelled 2027 is 2026-27, played out by May 2027, and what it
    earns is a place in the 2027-28 competitions. Getting this backwards would
    award last year's qualification to this year's finish, and both are real
    numbers so nothing would look wrong.
    """
    return f"{season}-{(season + 1) % 100:02d}"


@lru_cache(maxsize=None)
def _uefa_entrants(season: int):
    """Who entered Europe off the season labelled ``season``, as a frame.

    Cached because six leagues each want the same three articles, and the API
    is asked politely -- one request a second. Empty where the season has not
    settled yet: the article for a competition that has not been drawn has no
    participants, which is not a failure, it is May not having happened.
    """
    import pandas as pd

    from whul.sources import wikipedia

    rows = []
    for competition in wikipedia.COMPETITION_TITLES:
        try:
            entrants = wikipedia.load_entrants(competition, _uefa_season(season))
        except Exception as exc:  # noqa: BLE001 -- one competition must not stop the rest
            print(f"  UEFA entry: {competition} {_uefa_season(season)} unavailable "
                  f"({type(exc).__name__}), so no club is credited a place in it",
                  flush=True)
            continue
        for club, entry_round in entrants.items():
            rows.append({"team": club, "season": season,
                         "competition": competition, "entry_round": entry_round})
    return pd.DataFrame(rows, columns=["team", "season", "competition", "entry_round"])


def _concacaf_season(season: int) -> int:
    """The Champions Cup an MLS season earns a place in.

    MLS runs inside a calendar year and the Champions Cup runs February to June
    of the next one, so the 2025 season's finishers play the 2026 edition. The
    same off-by-one as the UEFA mapping and the same consequence if it is
    reversed: last year's qualification credited to this year's finish, both
    real numbers, nothing looking wrong.
    """
    return season + 1


@lru_cache(maxsize=None)
def _concacaf_entrants(season: int):
    """Which clubs entered the Champions Cup off the season labelled ``season``.

    UNVERIFIED, in the sense this repository uses: the Champions Cup article's
    Teams section has not been read from a machine that can reach Wikipedia --
    this sandbox answers 403 to it. The reader is written not to depend on the
    table's column names for exactly that reason. Run
    `python scripts/probe-concacaf-wikipedia.py` from somewhere with access
    before trusting a season's numbers.
    """
    import pandas as pd

    from whul.sources import wikipedia

    competition = "CONCACAF Champions Cup"
    year = _concacaf_season(season)
    try:
        entrants = wikipedia.load_entrants(competition, str(year))
    except Exception as exc:  # noqa: BLE001 -- one competition, not the league
        print(f"  Champions Cup entry: {year} unavailable "
              f"({type(exc).__name__}), so no MLS club is credited a place in it",
              flush=True)
        entrants = {}
    if not entrants:
        print(f"  Champions Cup entry: {year} listed nobody, so every MLS club "
              f"scores zero for qualifying -- eight points each, in silence, "
              f"if that is wrong", flush=True)
    return pd.DataFrame(
        [{"team": club, "season": season, "competition": competition,
          "entry_round": entry_round} for club, entry_round in entrants.items()],
        columns=["team", "season", "competition", "entry_round"],
    )


def _continental_entrants(key: str, seasons):
    """The continental places a league's own season earns, league by league.

    MLS was being handed the UEFA participant lists, which is how five seasons
    of Inter Milan came to be offered to the club matcher as Inter Miami.
    """
    import pandas as pd

    from whul.sources.espn import EUROPEAN_LEAGUES

    years = sorted(set(int(year) for year in seasons))
    if key in EUROPEAN_LEAGUES:
        frames = [_uefa_entrants(year) for year in years]
    elif key == "mls":
        frames = [_concacaf_entrants(year) for year in years]
    else:
        frames = []
    if not frames:
        return pd.DataFrame(
            columns=["team", "season", "competition", "entry_round"])
    return pd.concat(frames, ignore_index=True)


def _the_leagues_own(matches: pd.DataFrame, key: str, own: set) -> pd.DataFrame:
    """Keep the league's own clubs, by name or by the feed's id for them.

    A competition's scoreboard returns every match in it, so the rows have to be
    filtered back to the clubs this league is made of. Doing that on the display
    name alone assumes the feed calls a club the same thing in every
    competition, and it does not: Bayern's Champions League matches named a club
    the Bundesliga's own team list does not contain, so they were dropped, and
    Bayern finished a European week having apparently not played. Nothing said
    so -- the filter's whole job is to drop rows, and a row it should have kept
    looks exactly like the hundreds it should not.

    The id is used only to keep rows the name filter would drop, never to drop
    rows it would keep, because one id per club across competitions is
    UNVERIFIED from here. If the ids do not line up, this is the filter it
    always was.

    What is still dropped and looks like one of ours is named. Most dropped
    rows are lower-division cup opponents and correct; a name close to a club
    in the league is the one worth a human's attention.
    """
    from whul.scoring.soccer import _compare_key
    from whul.sources import espn

    by_name = matches["team"].isin(own)
    ours = {_compare_key(str(n)): str(n) for n in own}
    ids = espn.load_eligible_team_ids(key)
    by_id = (matches["team_id"].astype(str).isin(ids)
             if ids and "team_id" in matches.columns
             else pd.Series(False, index=matches.index))

    rescued = matches[by_id & ~by_name]
    if not rescued.empty:
        named = sorted(set(rescued["team"].astype(str)))
        print(f"  {key}: {len(rescued)} row(s) the league's own team list does "
              f"not name, kept because the feed gives them one of its own team "
              f"ids: {', '.join(named[:8])}", flush=True)

    dropped = matches[~(by_name | by_id)]
    if not dropped.empty:
        near_ours = sorted({
            str(t) for t in dropped["team"].astype(str).unique()
            if _compare_key(str(t)) in ours
        })
        if near_ours:
            print(f"  {key}: {len(near_ours)} club(s) dropped as not this league's, "
                  f"whose names match one that is: {', '.join(near_ours[:8])}",
                  flush=True)
    return matches[by_name | by_id]


def _soccer(key: str, category: str):
    """A club's league, cup and European matches, gathered into one total.

    Reading every competition is what gives the tiers meaning -- restricted to
    league fixtures, every win would be worth three points and the Champions
    League premium would never appear. But a competition's scoreboard returns
    *every* match in it, not only the ones this league's clubs played, so the
    rows have to be filtered back to the league's own clubs. Without that the
    Premier League pool was 213 clubs a season instead of 20, with Real Madrid
    and every lower-division cup opponent labelled Premier League.
    """
    def build():
        from whul.scoring import soccer
        from whul.sources import espn

        held: dict[str, object] = {}

        def load(seasons):
            matches = espn.load_soccer_matches(key, seasons)
            if matches.empty:
                return matches
            own = espn.load_eligible_teams(key)
            if own:
                matches = _the_leagues_own(matches, key, own)
            else:
                # Better to say so than to quietly benchmark against Europe.
                print(
                    f"  {key}: could not read the league's own clubs; the pool "
                    f"will include every opponent it met",
                    flush=True,
                )
            held["entry"] = _continental_entrants(key, seasons)
            return matches.assign(league=category)

        def score(matches, as_of=None):
            # `as_of` is the day being scored. The domestic league title is
            # gated on the season being over, and nobody holds one in
            # September; without it a backfilled day is judged against the
            # calendar of the run rather than of the day.
            entry = held.get("entry")
            scored = soccer.score_teams(
                matches, continental_entry=entry, as_of=as_of)
            missed = soccer.unmatched_continental_entry(scored, entry)
            if missed:
                # A name that does not match costs the club up to twelve points
                # and reads as nothing at all.
                print(
                    f"  {key}: {len(missed)} continental entrant(s) look like one "
                    f"of this league's clubs but matched none. The nearest club "
                    f"is named so a false alarm is obvious:",
                    flush=True,
                )
                for name, season, near in missed[:10]:
                    print(f"      {name} ({season})  nearest: {near}", flush=True)
            clashes = soccer.duplicate_continental_entry(scored, entry)
            if clashes:
                # One club cannot enter a competition twice, so this is always
                # a matching error. It is also the silent half: an entrant that
                # matches nobody is reported above, one that matches the wrong
                # club just quietly pays somebody.
                print(
                    f"  {key}: {len(clashes)} club(s) that two different "
                    f"entrants both resolved to, which one of them is not:",
                    flush=True,
                )
                for club, season, names in clashes[:10]:
                    print(f"      {club} ({season})  <-  {', '.join(names)}",
                          flush=True)
            _report_champions(key, scored)
            return scored

        return load, score

    return build


def _report_champions(key: str, scored: pd.DataFrame) -> None:
    """Who the league title was paid to, season by season.

    A title is ten points awarded to one club at the very top of the pool,
    which is exactly where the 99th percentile lives -- so getting it wrong
    moves the benchmark by most of ten points and nothing in the review says
    so. Ligue 1 fell 9.3 between two runs with the same pool depth, and there
    was no line anywhere to say whether a title had moved.

    Seasons with no champion are listed too. A season that ought to have one
    and does not is the quieter half of the same fault, and it does not
    announce itself by moving a number.
    """
    if scored.empty or "league_champion" not in scored.columns:
        return
    seasons = sorted(set(scored["season"]))
    won = scored[scored["league_champion"].astype(bool)]
    named = {int(row.season): [] for row in scored.itertuples()}
    for row in won.itertuples():
        named[int(row.season)].append(str(row.team))
    print(f"  {key} league title:", flush=True)
    for season in seasons:
        clubs = sorted(named.get(int(season), []))
        who = ", ".join(clubs) if clubs else "not awarded"
        shared = "  (shared)" if len(clubs) > 1 else ""
        print(f"      {season}  {who}{shared}", flush=True)


def _tour_season_labels(as_of: date) -> list[int]:
    """Every season label that can carry an event inside this league year.

    A tour's season and a league year are not the same year and do not even
    turn over together. This league year opened on 21 August 2026; the PGA
    Tour's 2026 season closed six days later with the TOUR Championship, and
    its 2027 season opened a fortnight after that with the Procore
    Championship -- played inside this league year and labelled with next
    year's number.

    Asked for the calendar year, ESPN returns the first and not the second. So
    the golf window closed on the twenty-seventh of August and stayed closed,
    and three weeks of the tour playing looked exactly like three weeks of the
    tour not playing: the pull succeeded every night, matched thirteen of the
    fifteen rostered golfers, and reported the same two events.

    Both labels are asked for and the league year decides. An event dated
    outside it is dropped by the window either way, so asking wide costs one
    request a night and guessing narrow cost a month.
    """
    from whul.config.league import SEASON

    return list(range(SEASON.start.year, SEASON.end.year + 1))


def _pga_players():
    from whul.scoring import golf
    from whul.sources import espn_individual

    return lambda seasons: espn_individual.load_results("pga", seasons), golf.score_events


#: What identifies one result row across both series, in columns both are given
#: on the way out. Neither feed's own shape can be used: ESPN calls the event
#: `tournament` and the driver `driver`, Jolpica calls them `race` and
#: `driver_name`, and only one of the two knows what a sprint is.
#:
#: The event id rather than its name, because a series can run two races at the
#: same track in one year -- ESPN's own id for NASCAR, the round number for
#: Formula 1, both stable within a season.
MOTORSPORT_KEYS = ("series", "season", "event_key", "session", "driver")

#: One completed game, for the sources that read a schedule. Every one of them
#: -- the NCAA leagues through their own API or a team's ESPN schedule, MLB
#: through the Stats API, the NBA through ESPN's scoreboard -- returns one row
#: per game carrying the feed's own id for it, and a game that has been played
#: cannot be un-played. So a night that comes back without one is never a
#: correction: the NCAA walks twenty weeks and skips any that fails, and Ohio
#: State's win left its ledger on the sixteenth of September that way.
GAME_KEYS = ("season", "game_id")


def _motorsports_players():
    """Both series, in one frame, so both can be written down.

    Formula 1 used to reach the scorer through a closure: the loader returned
    NASCAR and left F1 in a dict beside it. Only what a loader *returns* passes
    through the ledger, so half the sport had nothing keeping what the feed
    forgot -- and Jolpica forgot. Andrea Kimi Antonelli's Spanish and Italian
    Grands Prix were in his profile on the fifth of September, gone on the
    sixth, back on the seventh and gone again on the eighth, each disappearance
    a fifty-point fall in the standings for a driver who had raced.

    A race that has been run cannot be un-run, so a short answer about one is
    always wrong and never a correction. That is what makes this preventable
    rather than reportable.
    """
    from whul.scoring import motorsport
    from whul.sources import espn_individual, jolpica

    def load(seasons):
        nascar = espn_individual.load_results("nascar", seasons)
        f1 = jolpica.load_results(seasons)
        frames = []
        if nascar is not None and not nascar.empty:
            frames.append(nascar.assign(
                series="NASCAR", session="",
                event_key=nascar["event_id"].astype(str),
                driver=nascar["driver"].astype(str)))
        if f1 is not None and not f1.empty:
            frames.append(f1.assign(
                series="F1",
                session=f1["is_sprint"].fillna(False).map(
                    {True: "sprint", False: ""}),
                event_key=f1["round"].astype(str),
                driver=f1["driver_name"].astype(str)))
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def score(rows):
        if rows is None or rows.empty or "series" not in rows.columns:
            return motorsport.race_events(rows, None)
        series = rows["series"].astype(str)
        return motorsport.race_events(rows[series == "NASCAR"], rows[series == "F1"])

    return load, score


def _tennis_live():
    """The current tennis season, from the app's database and today's feed.

    Three vintages of the same data. The static snapshot ends in February; the
    tennis2026 app's own database carries on from there, because its scrapers
    keep writing; and the Flashscore feed covers the last seven days, which is
    all it serves. The database is the one that closes the gap -- the feed alone
    forgets a week every week.
    """
    from whul.scoring import tennis
    from whul.sources import flashscore, tennis2026

    def load(_years):
        frames = []
        try:
            frames.append(tennis2026.load_matches())
        except FileNotFoundError as exc:
            # Not fatal: the feed still covers the last week. But it is the
            # difference between the season and the last seven days of it.
            print(f"  tennis2026 database unavailable ({exc.args[0].splitlines()[0]})",
                  flush=True)
        frames.append(flashscore.load_matches())
        frames = [f for f in frames if f is not None and not f.empty]
        if not frames:
            return pd.DataFrame()
        both = pd.concat(frames, ignore_index=True)
        # The two overlap over the last week; the same win must not be paid
        # twice, and either copy will do. The loser is part of what makes a
        # match unique: a round-robin group gives a player three wins in the
        # same round of the same tournament, and without it two of the three
        # were being dropped every November.
        return both.drop_duplicates(
            subset=["season", "tournament", "round", "winner", "loser"],
            keep="first",
        )

    # Losses count here and not in the benchmark: a rostered player who lost
    # their opening match has played, and the profile should say so rather than
    # leave them looking absent. The row is worth nothing, so no total moves.
    return load, lambda matches: tennis.match_events(matches, losses=True)


def _tennis_players():
    """History comes from the snapshot; the live feed reaches back a fortnight.

    The snapshot is the only surviving copy of the Sackmann archive, and it
    resolves each tournament's category through the calendar rather than
    guessing from the field, so a benchmark built from it is built from the
    same tier definitions the season will be scored with.
    """
    from whul.scoring import tennis
    from whul.sources import snapshot

    return lambda seasons: snapshot.load_matches(seasons), tennis.match_events


#: How the feeds that are not ESPN number their seasons, for the leagues whose
#: play crosses new year. Without these the season asked for is the calendar
#: year, which is the right answer for only part of the league year:
#:
#:   NFL  -- nflverse names a season for the year it starts, so from January
#:           the calendar year asks for *next* season and the playoffs and the
#:           Super Bowl return nothing.
#:   NHL  -- the API names a season for the year it ends, so from the league
#:           year's opening until December the calendar year asks for the
#:           season that just finished. Its summaries are aggregates with no
#:           date on them, so nothing downstream would drop them: every player
#:           would be credited with a complete previous season.
#:
#: Both are silent. One understates, the other overstates, and neither raises.
FEED_WINDOWS: dict[str, tuple[tuple[int, int], tuple[int, int], str]] = {
    # From August so the preseason weeks nflverse already publishes are inside
    # the window, rather than the league reading as "not started" in late August.
    "nfl": ((8, 1), (2, 20), "starts"),
    # From mid-September, because the 2026-27 season opens on the 29th and a
    # window starting 1 October puts opening night outside it: the source
    # answered "no NHL season has been played inside this league year yet" on
    # the two days it had, and only began pulling on the 1st. Nothing was lost
    # permanently -- the feed reports season totals, so the 29th and 30th
    # arrived late rather than never -- but two days of zeroes on opening
    # weekend is exactly when someone looks. The previous season ends 30 June,
    # so there is nothing in September for a wider window to pick up wrongly.
    "nhl": ((9, 15), (6, 30), "ends"),
}


def _feed_seasons(feed: str, league: str):
    """Every season a non-ESPN feed numbers that the league year touches."""
    def seasons(day: date) -> list[int]:
        from whul.config.league import SEASON, season_start
        from whul.sources import season_window

        return season_window.overlapping(
            FEED_WINDOWS[feed], season_start(league), min(day, SEASON.end)
        )

    return seasons


def _espn_seasons(key: str, league: str = ""):
    """Every season this feed numbers that the league year touches.

    Usually one: a season running August to May sits inside a league year that
    does the same. Two for the leagues playing inside a calendar year -- MLS
    and the NWSL -- whose league year catches the tail of one season and the
    front of the next, and two again for any league in the last weeks of the
    year, when the next season has kicked off before the year is out. Computed
    from the season windows rather than listed, so a league added later is
    right without anyone remembering this.

    An empty list is a real answer: the league has not played inside this
    league year yet. It is not the same as a feed with nothing in it, and
    ``_pull`` says which.
    """
    def seasons(day: date) -> list[int]:
        from whul.config.league import SEASON, season_start
        from whul.sources import espn

        # The league's own start where it has one, because a competition that
        # was already under way when the year opened counts from its own first
        # matchday -- and a season may overlap only that earlier stretch.
        opens = season_start(league) if league else SEASON.start
        return espn.seasons_overlapping(key, opens, min(day, SEASON.end))

    return seasons


NCAA_CATEGORIES = {
    "ncaaf": "NCAAF", "ncaam": "NCAAM", "ncaaw": "NCAAW",
    "ncaabaseball": "NCAA Baseball", "ncaasoftball": "NCAA Softball",
}

SOCCER_CATEGORIES = {
    "epl": "Premier League", "laliga": "La Liga", "seriea": "Serie A",
    "bundesliga": "Bundesliga", "ligue1": "Ligue 1", "mls": "MLS", "nwsl": "NWSL",
}


def _register(*sources: Source) -> dict[str, Source]:
    return {s.key: s for s in sources}


SOURCES: dict[str, Source] = _register(
    Source("nfl", "NFL", "Player", _nfl_players, live=_nfl_players_live,
           reliability="verified",
           seasons_for=_feed_seasons("nfl", "NFL"),
           # One player's week. nflverse republishes the whole season file
           # every week, so a week that is served and then is not is a file
           # that failed to read -- and load_player_stats collects that season
           # into `missing` and returns the rest, which is a quiet way to lose
           # every NFL player in a year.
           accumulates=("season", "week", "player_id"),
           note="nflverse release parquet; the only source reachable without a proxy"),
    Source("nfl-teams", "NFL", "Team", _nfl_teams, reliability="verified",
           seasons_for=_feed_seasons("nfl", "NFL"),
           # One game. nflverse republishes the whole schedule file every
           # week, the same way it does the player stats, so a week that is
           # served and then is not is a file that failed to read rather than
           # a week nobody played -- and the ledger is what keeps the games it
           # forgot. It is also where the head-to-head table reads NFL from:
           # the frame is one row per game with both clubs and both scores,
           # and nothing was keeping it.
           accumulates=GAME_KEYS),
    Source("mlb", "MLB", "Player", _mlb_players, live=_mlb_players_live,
           post_normalize=_mlb_two_way, cumulative=True,
           # For the rostered names: their lines come from their game logs.
           roster_scoped=True,
           seasons_for=_league_year_seasons,
           note="Stats API; rostered players' lines summed from their game "
                "logs, one row per player-role, folded after normalization by "
                "the two-way rule"),
    Source("mlb-teams", "MLB", "Team", _mlb_teams, live=_mlb_teams_live,
           seasons_for=_league_year_seasons, accumulates=GAME_KEYS,
           note="a live contract year is scored on the half already played"),
    Source("nba", "NBA", "Player", _nba_players, live=_nba_players_live,
           seasons_for=_espn_seasons("nba", "NBA"),
           # One player's game. The walk asks ESPN for a date and then for each
           # game on it, and skips anything that raises on either request -- so
           # a night that times out is a night nobody played, and the players
           # who played it lose it.
           accumulates=("season", "game_id", "athlete_id"),
           note="ESPN box scores, one date at a time -- slow to backfill"),
    Source("nba-teams", "NBA", "Team", _nba_teams, accumulates=GAME_KEYS,
           seasons_for=_espn_seasons("nba", "NBA"),
           note="ESPN scoreboard; hoopR's archive stops at 2023"),
    Source("nhl", "NHL", "Player", _nhl_players, live=_nhl_players_live,
           scale_for="NHL",
           seasons_for=_feed_seasons("nhl", "NHL"),
           note="82-game history lifted to the 84-game 2026-27 season"),
    # No `scale_for`: a club's 82-game history is lifted at source, its
    # regular-season terms only, by `score_teams`. Lifting the finished bar as
    # well paid the two extra games twice over.
    Source("nhl-teams", "NHL", "Team", _nhl_teams,
           live=lambda: _nhl_teams(strict=False),
           seasons_for=_feed_seasons("nhl", "NHL")),
    Source("pga", "PGA", "Player", _pga_players, windowed=True,
           seasons_for=_tour_season_labels,
           # One row per golfer per tournament, keyed on ESPN's own id for the
           # event: a tournament that has been played cannot be un-played, so a
           # feed that comes back without one is never correcting anything.
           accumulates=("season", "event_id", "player")),
    Source("motorsports", "Motorsports", "Player", _motorsports_players, windowed=True,
           produces=("F1", "NASCAR"), accumulates=MOTORSPORT_KEYS,
           note="one pull, two benchmarks -- each series against itself"),
    Source("tennis", "Tennis", "Player", _tennis_players, live=_tennis_live,
           windowed=True, produces=("ATP", "WTA"),
           # The match itself, not one feed's id for it: the same match
           # arrives from tonight's feed, from the database the history was
           # seeded from, and from a list typed by hand, and a key only one of
           # them can produce would pay for it three times. The loser belongs
           # in it -- a round-robin group gives a player three wins in the same
           # round of the same tournament, and a key without the opponent keeps
           # one of them.
           accumulates=("season", "tournament", "round", "winner", "loser"),
           note="one pull, two benchmarks; the 2022-23 window is the earliest"),
    *[
        Source(key, category, "Team", _ncaa(key, category),
               live=_ncaa_live(key, category), roster_scoped=True,
               accumulates=GAME_KEYS,
               seasons_for=_espn_seasons(key, category))
        for key, category in NCAA_CATEGORIES.items()
    ],
    *[
        Source(key, category, "Team", _soccer(key, category),
               seasons_for=_espn_seasons(key, category),
               # The walk reads a competition one date at a time, and a date
               # that will not read is a day of matches missing from the pull
               # rather than a day nobody played. Arsenal's EFL Cup win was
               # there on the fifteenth and gone on the sixteenth, five points
               # with it, and the same night took Liverpool's and one of Real
               # Madrid's league matches. Nothing said so: the club simply
               # scored less than it had the day before.
               #
               # The match itself, not the feed's id for it. An id is exactly
               # right until it is blank, and a blank one would key every
               # unidentified match in a competition to the same row and lose
               # all but the last. The two legs of a tie are the case this has
               # to separate, and they differ by date.
               #
               # No season: `load_soccer_matches` drops `season_year` on the
               # way out -- "the feed's season label chose the rows; it is not
               # for the scorers to read" -- and naming it here took every
               # club-soccer pull down with a KeyError for two days. The date
               # carries the year anyway, so nothing is lost by not saying it
               # twice.
               accumulates=("competition_key", "date", "team", "opponent"))
        for key, category in SOCCER_CATEGORIES.items()
    ],
    # The seasons asked for are the European shape only. MLS runs inside a
    # calendar year and so spans two of them, but this source is a season
    # aggregate with no per-match date, so asking for both would add a whole
    # season that falls outside the league year rather than the share of it
    # that belongs here. Overstating is worse than the gap, so the MLS half
    # waits for a dated source -- which this one needs anyway, being 403.
    Source("intl-soccer", "Intl Soccer", "Team", _intl_soccer(),
           produces=("Men's Intl Soccer", "Women's Intl Soccer"),
           seasons_for=_intl_seasons, dated_by_source=True,
           benchmark_seasons=8,
           note="martj42 ledgers; one pull, two benchmarks -- the men's game "
                "and the women's are normalized against themselves"),
    Source("soccer-players", "Club Soccer", "Player", _fotmob_players,
           live=lambda: _fotmob_players(live=True),
           produces=("Premier League", "La Liga", "Serie A", "Bundesliga",
                     "Ligue 1", "MLS"),
           seasons_for=_espn_seasons("epl", "Premier League"),
           note="FotMob, match by match: one request a day and one a match, "
                "each kept once settled; six benchmarks, each league "
                "against itself"),
    *(
        # One league's players without walking the other five. Correcting MLS
        # alone used to mean re-pulling every European league and its cups --
        # an hour and a half to answer a question about one group, which in
        # practice means the question gets answered by guessing instead.
        #
        # Each pulls its own league, its own domestic cups and its own
        # continental competitions, and attributes by its own clubs, so a
        # subset is not a different calculation from the whole -- it is the
        # same one over fewer leagues. Shared competitions are cached, so
        # naming several of these costs no more than soccer-players does.
        Source(f"{key}-players", category, "Player",
               (lambda c=category: _fotmob_players(only=(c,))),
               live=(lambda c=category: _fotmob_players(only=(c,), live=True)),
               produces=(category,),
               seasons_for=_espn_seasons(key, category),
               note=f"{category} players alone, for recomputing one group")
        for category, key in PLAYER_LEAGUES.items()
    ),
    # NWSL players: no roster category holds one yet, so not part of
    # soccer-players and not pulled nightly, but the benchmark is ready for
    # the day one does. FotMob carries full NWSL player lines and no shot map,
    # so the highlight bonus is absent from the pool as it will be from the
    # scores.
    Source("nwsl-players", "NWSL", "Player",
           (lambda: _fotmob_players(only=("NWSL",))),
           live=(lambda: _fotmob_players(only=("NWSL",), live=True)),
           produces=("NWSL",),
           seasons_for=_espn_seasons("nwsl", "NWSL"),
           note="NWSL players, FotMob match by match; benchmark only until "
                "NWSL players are rostered"),
)

#: Run in this order. Cheap, verified sources first, so a failure late in the
#: list still leaves a reviewable set of the leagues that did work.
#: Each league's team pull ahead of its players: the team pull is where a
#: championship is seen decided (``whul.finals``), and the players' bonuses
#: held for it are credited the same night rather than the next.
ORDER = [
    "nfl-teams", "nfl", "tennis", "pga", "motorsports",
    "nhl-teams", "nhl", "mlb-teams", "mlb", "nba-teams", "nba",
    "soccer-players", "intl-soccer",
    *NCAA_CATEGORIES, *SOCCER_CATEGORIES,
]


def resolve(names: list[str] | None) -> list[Source]:
    """Sources for the given keys, in run order. ``None`` means all of them."""
    if not names:
        return [SOURCES[key] for key in ORDER if key in SOURCES]
    unknown = sorted(set(names) - set(SOURCES))
    if unknown:
        raise KeyError(
            f"no benchmark source for {unknown}; known keys: {', '.join(sorted(SOURCES))}"
        )
    ranked = {key: i for i, key in enumerate(ORDER)}
    chosen = sorted((SOURCES[n] for n in dict.fromkeys(names)),
                    key=lambda s: ranked.get(s.key, 99))

    # Naming a subset alongside the source it comes from would compute one
    # group twice and keep whichever finished last -- two numbers for the same
    # thing, no error, and no way to tell from the output which one was stored.
    seen: dict[tuple[str, str], str] = {}
    clashes = []
    for source in chosen:
        for group in source.produces or ():
            before = seen.get((group, source.asset_type))
            if before:
                clashes.append(f"{group} {source.asset_type.lower()}s, from both "
                               f"{before} and {source.key}")
            seen[(group, source.asset_type)] = source.key
    if clashes:
        raise KeyError(
            "these would each be computed twice: " + "; ".join(clashes)
            + ". Name one or the other."
        )
    return chosen
