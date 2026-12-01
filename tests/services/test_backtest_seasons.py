"""Target Backtests read 2025-26 or 2026-27, defaulting to 2025-26 (#104).

A season other than the published one is read from retained Publications.
These tests drive the real season seams end to end: Publications composed
through ``PublicationService`` into a migrated SQLite database, the real
``DatabaseFirstPublicationReader``, game-log repository, and Diet repository,
and the Backtest, preview, and validator services over them.  The 2025-26
season is published first, then 2026-27 activates, so every past-season read
must come from the pointer history rather than the live pointer.  Whatever
is published, an omitted season reads 2025-26.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.config.settings import (
    MatchupScoreSettings,
    NBASeasonSettings,
    RuntimeSettings,
)
from app.domain.publication_integrity import canonical_publication_json
from app.domain.team_matchup_taxonomy import PLAY_TYPES, SHOT_TYPE_SLICES
from app.errors import InvalidInputError, SeasonUnavailableError
from app.migrations import run_migrations
from app.models.collection_control import PublicationVersion
from app.models.user import User
from app.services.backtest_season import BacktestSeason
from app.services.collection_control import PublicationService
from app.services.database_first_activation import DatabaseFirstPublicationReader
from app.services.player_diet import PlayerDietRepository
from app.services.player_game_log_repository import PlayerGameLogRepository
from app.services.statistic_catalog import StatisticCatalog
from app.services.target_backtest import (
    BACKTEST_PUBLICATION_STREAM_KEYS,
    TargetBacktestService,
)
from app.services.target_preview import PREVIEW_PUBLICATION_STREAM_KEYS, TargetPreviewService
from app.services.target_resolution import TargetResolutionService
from app.services.user_service import UserService
from tests import test_target_backtest as bt
from tests import test_target_resolution as res
from tests.support.season_rollover import cut_over_if_held

OWNER = "test-uid"
LAST = "2025-26"
NEW = "2026-27"
NOW = datetime(2026, 10, 3, tzinfo=UTC)
CORNER_THREE = bt.CORNER_THREE
#: Each Base's stream, unit, provider, and full slice partition; the first
#: slice is the one ``EVERY_BASE`` qualifies on.
DIET_STREAMS = {
    "shot_zones": ("exact_shot_zones", "field_goal_attempts", "nba_stats", bt.SHOT_ZONES),
    "play_types": ("synergy_play_types", "possessions", "nba_synergy", PLAY_TYPES),
    "shot_types": ("grouped_shot_types", "field_goal_attempts", "nba_stats", SHOT_TYPE_SLICES),
    "assist_locations": (
        "player_assist_locations",
        "assists",
        "pbp_stats",
        (
            "Corner3Assists",
            "Arc3Assists",
            "AtRimAssists",
            "ShortMidRangeAssists",
            "LongMidRangeAssists",
        ),
    ),
}
DIET_STREAM_KEYS = frozenset(stream for stream, *_rest in DIET_STREAMS.values())


def _unpinned():
    """Settings with no ``NBA_CURRENT_SEASON`` pin: the pointer decides."""

    return RuntimeSettings(
        environment="testing",
        nba=NBASeasonSettings.model_construct(_fields_set=set(), current_season=NEW),
        matchup_scores=MatchupScoreSettings(),
    )


#: LeBron's points per game each season, so a season's averages are its own.
POINTS = {LAST: 30, NEW: 12}
#: Tatum's Corner 3 share each season: last season's league baseline is
#: (0.42 + 0.30) / 2 = 0.36, this season's (0.1 + 0.1) / 2 = 0.1.
TATUM_CORNER_THREE = {LAST: 0.30, NEW: 0.1}


def _log(player_id, name, season, game_id, game_date, opponent_id, opponent):
    record = bt._row(
        player_id,
        name=name,
        points=POINTS[season],
        game_id=game_id,
        game_date=game_date,
        opponent_team_id=opponent_id,
        opponent_team_tricode=opponent,
    )
    row = asdict(record)
    row["season"] = season
    row["game_date"] = game_date.isoformat()
    return row


def _season_logs(season, *, okc_games, games=5):
    """LeBron's ``games``-game season, ``okc_games`` of them against OKC.

    In 2025-26 Embiid plays for OKC in those games, so he is a defender the
    opponent fielded last season and never this one.
    """

    prefix = "00225" if season == LAST else "00226"
    start = date(2026, 1, 1) if season == LAST else date(2026, 10, 22)
    rows = []
    for index in range(games):
        game_id, game_date = f"{prefix}{index:05d}", start + timedelta(days=index)
        against_okc = index < okc_games
        rows.append(
            _log(
                bt.LEBRON,
                "LeBron James",
                season,
                game_id,
                game_date,
                *((bt.OKC, "OKC") if against_okc else (bt.BOS, "BOS")),
            )
        )
        if against_okc and season == LAST:
            rows.append(
                {
                    **_log(bt.EMBIID, "Joel Embiid", season, game_id, game_date, bt.LAL, "LAL"),
                    "team_id": bt.OKC,
                    "team_tricode": "OKC",
                    "is_home": False,
                }
            )
    return rows


#: LeBron's share of each other Base's one slice: last season's clears every
#: Qualifier in ``EVERY_BASE``, this season's clears none.
OTHER_BASE_SHARE = {LAST: 0.5, NEW: 0.005}


def _diet_rows(base, season, corner_three, *, games=10):
    stream, unit, provider, slices = DIET_STREAMS[base]

    def shares(player_id):
        if base != "shot_zones":
            share = OTHER_BASE_SHARE[season] if player_id == bt.LEBRON else 0.3
            rest = round((1 - share) / (len(slices) - 1), 6)
            return {slice_key: share if index == 0 else rest for index, slice_key in enumerate(slices)}
        if player_id == bt.TATUM:
            return bt._zone_diet(TATUM_CORNER_THREE[season], 0.2)
        return bt._zone_diet(corner_three, 0.2)

    return {
        "base": base,
        "rows": [
            {
                "player_id": player_id,
                "slice_key": slice_key,
                "share": share,
                "volume": 100.0,
                "games_played": games,
                "volume_unit": unit,
                "provider": provider,
            }
            for player_id in (bt.LEBRON, bt.TATUM)
            for slice_key, share in shares(player_id).items()
        ],
    }


class CutoverChecks:
    """The cutover's per-publication verdicts on held candidates, set per stream.

    The reader's real checks (authority, every governed game of all thirty
    teams, Readiness Rules) are covered by ``test_selected_season_reads``; this
    world's five-game season could never pass them, so every candidate here
    passes unless a test refuses its stream, withdraws its ledger lineage, or
    names its stream ``not_ready``: one whose Readiness Rule does not hold.
    """

    def __init__(self):
        self.refused = {}
        self.withdrawn = set()
        self.not_ready = set()

    def season_candidate_refusal(self, session, stream, candidate, *, season, ledger_lineage, readiness_rule):
        if readiness_rule and candidate.stream_key in self.not_ready:
            return "serving_season_not_ready"
        return self.refused.get(candidate.stream_key)

    def season_candidate_lineage_refusals(self, session, candidates, *, as_created=False):
        return {
            candidate.publication_id: "ledger_lineage_withdrawn"
            if candidate.stream_key in self.withdrawn
            else None
            for _stream, candidate in candidates
        }


class World:
    """One database whose Publications move through a season rollover."""

    def __init__(self, engine):
        self.engine = engine
        run_migrations(self.engine)
        with self.engine.begin() as connection:
            connection.execute(
                User.__table__.insert(),
                {
                    "firebase_uid": OWNER,
                    "email": "owner@example.com",
                    "display_name": OWNER,
                    "photo_url": None,
                    "created_at": NOW,
                    "last_login": NOW,
                    "is_active": True,
                },
            )
        self.publications = PublicationService(self.engine, clock=lambda: NOW)
        for stream in BACKTEST_PUBLICATION_STREAM_KEYS:
            self.publications.register_stream(
                stream,
                provider="ledger",
                owner="railway",
                required_observations=(),
                publication_strategy="replace",
                enabled=True,
                freshness_rule="cutoff_current",
            )
        self.checks = CutoverChecks()
        self.reader = DatabaseFirstPublicationReader(
            self.engine, clock=lambda: NOW, season_candidates=self.checks
        )
        self.settings = _unpinned()
        self.logs = PlayerGameLogRepository(
            self.engine,
            statistic_catalog=StatisticCatalog.load_default(),
            stats_surface_season=LAST,
            clock=lambda: NOW,
            stats_surface_max_age=timedelta(hours=30),
            publication_reader=self.reader,
        )
        self.users = UserService(
            self.engine,
            settings=self.settings,
            player_logs=self.logs,
            publication_reader=self.reader,
        )

    def compose(self, stream, season, payload, *, hold=False, cutoff=NOW):
        """Activate one Publication through the pointer-advancing write path.

        ``hold`` leaves a season other than the published one held as a
        candidate, as composition does until the operator's cutover.

        A Diet stream's public compose also demands the collection manifest
        and observations that authorized it; those are not what these tests
        are about, so every prepared payload takes the pointer advance (and
        its pointer-history row) the public compose ends in directly.
        """

        with Session(self.engine) as session, session.begin():
            version = self.publications._compose_active_in_session(
                session,
                stream_key=stream,
                season=season,
                cutoff=cutoff,
                encoded=canonical_publication_json(payload),
                payload=payload,
                expected_fence=None,
                reason=None,
                provenance_ids=set(),
                now=NOW,
                derive_expected_fence_from_lock=True,
            )
            if not hold:
                cut_over_if_held(self.publications, version, session=session)

    def publish_season(self, season, *, okc_games, corner_three):
        """Activate one season's five Backtest streams."""

        self.compose(
            "player_game_logs",
            season,
            {"rows": _season_logs(season, okc_games=okc_games)},
        )
        for _base, (stream, *_rest) in DIET_STREAMS.items():
            self.publish_diet(stream, season, corner_three=corner_three)

    def publish_diet(self, stream, season, *, corner_three):
        base = next(base for base, (key, *_) in DIET_STREAMS.items() if key == stream)
        self.compose(stream, season, _diet_rows(base, season, corner_three))

    def backtests(self, *, redis_client=None, athlete_catalog=None):
        return TargetBacktestService(
            targets=self.users,
            player_logs=self.logs,
            player_diets=PlayerDietRepository(self.engine, publication_reader=self.reader),
            statistic_catalog=StatisticCatalog.load_default(),
            settings=self.settings,
            publication_reader=self.reader,
            engine=self.engine,
            redis_client=redis_client,
            athlete_catalog=athlete_catalog,
        )

    def saved_target(self, **conditions):
        return self.users.create_target(OWNER, opponent="OKC", qualifiers=[CORNER_THREE], **conditions)

    def revoke(self, stream, season, *, column="revoked_at"):
        """Withdraw (or, with ``retired_at``, retire) the season's latest row."""

        with self.engine.begin() as connection:
            connection.execute(
                text(
                    f"UPDATE publication_pointer_history SET {column} = :stamp "
                    "WHERE history_id = (SELECT history_id FROM "
                    "publication_pointer_history WHERE stream_key = :stream "
                    "AND season = :season AND revoked_at IS NULL "
                    "AND retired_at IS NULL ORDER BY fence DESC LIMIT 1)"
                ),
                {"stamp": "2026-10-03 12:00:00.000000", "stream": stream, "season": season},
            )


@pytest.fixture
def world(tmp_path):
    built = World(create_engine(f"sqlite:///{tmp_path / 'seasons.sqlite3'}"))
    built.publish_season(LAST, okc_games=2, corner_three=0.42)
    yield built
    built.engine.dispose()


def _fitting(body):
    return [player["canonical_id"] for player in body["players"]]


def _activate_new_season(world):
    """Activate 2026-27: one OKC game, and a Diet LeBron does not fit."""

    world.publish_season(NEW, okc_games=1, corner_three=0.1)


def _open_new_season(world):
    """Cut over to 2026-27 with the Diets trailing: only the game logs move."""

    world.compose("player_game_logs", NEW, {"rows": _season_logs(NEW, okc_games=1)})


def _hold_new_season(world, *, okc_games=1, without=(), games=5, cutoffs=None):
    """Hold a 2026-27 candidate of every Backtest stream but ``without``, as before its cutover.

    LeBron's 2026-27 Corner 3 share is 0.5, so he fits ``CORNER_THREE`` in
    both seasons and the shares say which season served.  Tatum plays for
    OKC in 2026-27's first game, so he is a defender only 2026-27 fielded.
    ``games`` is the season's length in game logs and Diets alike.
    ``cutoffs`` sets a stream's cutoff; every other stream's is ``NOW``.
    """

    cutoffs = cutoffs or {}

    rows = _season_logs(NEW, okc_games=okc_games, games=games)
    first = rows[0]
    rows.append(
        {
            **_log(bt.TATUM, "Jayson Tatum", NEW, first["game_id"], date(2026, 10, 22), bt.LAL, "LAL"),
            "team_id": bt.OKC,
            "team_tricode": "OKC",
            "is_home": False,
        }
    )
    world.compose(
        "player_game_logs", NEW, {"rows": rows}, hold=True, cutoff=cutoffs.get("player_game_logs", NOW)
    )
    for base, (stream, *_rest) in DIET_STREAMS.items():
        if stream not in without:
            world.compose(
                stream,
                NEW,
                _diet_rows(base, NEW, 0.5, games=games),
                hold=True,
                cutoff=cutoffs.get(stream, NOW),
            )


def _pin(world, season):
    world.settings = RuntimeSettings(
        environment="testing",
        nba=NBASeasonSettings(current_season=season),
        matchup_scores=MatchupScoreSettings(),
    )
    world.users = UserService(
        world.engine,
        settings=world.settings,
        player_logs=world.logs,
        publication_reader=world.reader,
    )


def _season(body):
    return body["season"], body["season_reason"]


# --- the default ------------------------------------------------------------


def test_while_2025_26_is_published_the_default_reads_it_live(world):
    target = world.saved_target()

    body, _ = world.backtests().backtest(OWNER, target["id"])

    assert _season(body) == (LAST, "default")
    assert body["published_season"] == LAST
    assert _fitting(body) == [bt.LEBRON]
    assert body["games_considered"] == {"played": 2, "kept": 2}


def test_a_pin_on_2026_27_before_its_first_game_keeps_the_2025_26_default(world):
    """Pinned to 2026-27 before its first game: nothing is published for it."""

    target = world.saved_target()
    _pin(world, NEW)

    body, _ = world.backtests().backtest(OWNER, target["id"])

    assert _season(body) == (LAST, "default")
    assert body["published_season"] == NEW
    assert _fitting(body) == [bt.LEBRON]
    assert body["games_considered"] == {"played": 2, "kept": 2}
    assert body["players"][0]["season_averages"]["PTS"] == 30.0
    assert body["players"][0]["shares"][0]["league_average_share"] == 0.36


def test_the_default_reads_retained_rows_when_2025_26_is_not_published(world):
    """The live game logs still name 2025-26, but the pin makes it retained."""

    target = world.saved_target()
    _pin(world, NEW)
    # One stream activating 2026-27 early does not change last season.
    world.publish_diet("exact_shot_zones", NEW, corner_three=0.1)
    service = world.backtests()

    body, _ = service.backtest(OWNER, target["id"])
    assert _season(body) == (LAST, "default")
    assert body["players"][0]["shares"][0]["share"] == 0.42

    world.revoke("player_game_logs", LAST)
    with pytest.raises(SeasonUnavailableError, match="player_game_logs"):
        service.backtest(OWNER, target["id"])


def test_the_defaults_cache_entry_survives_the_new_seasons_first_activation(world):
    target = world.saved_target()
    _pin(world, NEW)
    redis = bt.FakeRedis()
    service = world.backtests(redis_client=redis)

    default, default_state = service.backtest(OWNER, target["id"])
    _open_new_season(world)
    again, again_state = service.backtest(OWNER, target["id"])
    requested, requested_state = service.backtest(OWNER, target["id"], season=LAST)

    assert (default_state, again_state, requested_state) == ("miss", "hit", "hit")
    assert again == default
    assert requested == {**default, "season_reason": "requested"}


def test_an_explicit_season_overrides_the_default(world):
    target = world.saved_target()
    _pin(world, NEW)
    service = world.backtests()

    body, _ = service.backtest(OWNER, target["id"], season=LAST)

    assert _season(body) == (LAST, "requested")
    # 2026-27 is requestable, and with nothing published it is unavailable,
    # never an empty Backtest.
    with pytest.raises(SeasonUnavailableError, match="2026-27.*player_game_logs"):
        service.backtest(OWNER, target["id"], season=NEW)


def test_a_requested_2026_27_with_nothing_published_is_unavailable(world):
    """Unpinned, with only 2025-26 ever published."""

    target = world.saved_target()

    with pytest.raises(SeasonUnavailableError, match="2026-27.*player_game_logs") as refused:
        world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert (refused.value.status_code, refused.value.code) == (503, "season_unavailable")
    assert refused.value.public_details == {
        "season": NEW,
        "published_season": LAST,
        "stream": "player_game_logs",
    }


def test_the_default_follows_the_diets_serving_season(world):
    target = world.saved_target()
    _open_new_season(world)
    service = world.backtests()

    trailing, _ = service.backtest(OWNER, target["id"])
    # The Diets still serve 2025-26, so 2026-27 has none to read.
    with pytest.raises(SeasonUnavailableError, match="2026-27.*exact_shot_zones"):
        service.backtest(OWNER, target["id"], season=NEW)

    assert (*_season(trailing), trailing["published_season"]) == (LAST, "default", NEW)
    assert _fitting(trailing) == [bt.LEBRON]
    assert trailing["games_considered"] == {"played": 2, "kept": 2}
    assert trailing["players"][0]["season_averages"]["PTS"] == 30.0

    _activate_new_season(world)
    switched, _ = service.backtest(OWNER, target["id"])

    # Once the Diets switch, the default is 2026-27, however thin.
    assert (*_season(switched), switched["published_season"]) == (NEW, "default", NEW)
    assert switched["games_considered"] == {"played": 1, "kept": 1}
    assert _fitting(switched) == []


# --- 2026-27 before its cutover (crf04/statsplus-backend#625) ----------------


def _assert_held_2026_27(body, *, okc_games=1):
    """2026-27's held shares, baseline and games, never 2025-26's."""

    assert (*_season(body), body["published_season"]) == (NEW, "requested", LAST)
    assert _fitting(body) == [bt.LEBRON]
    assert body["games_considered"] == {"played": okc_games, "kept": okc_games}
    lebron = body["players"][0]
    # 2025-26 read 0.42 against a 0.36 baseline.
    assert lebron["shares"][0]["share"] == 0.5
    assert lebron["shares"][0]["league_average_share"] == 0.3
    assert lebron["season_averages"]["PTS"] == 12.0
    assert [game["stats"]["PTS"] for game in lebron["games"]] == [12.0] * okc_games


@pytest.mark.parametrize("redis_client", [None, bt.FakeRedis], ids=("no-cache", "cache"))
def test_a_2026_27_backtest_reads_its_held_candidates_once_every_stream_serves(world, redis_client):
    target = world.saved_target()
    _hold_new_season(world)

    body, _ = world.backtests(redis_client=redis_client and redis_client()).backtest(
        OWNER, target["id"], season=NEW
    )

    _assert_held_2026_27(body)


@pytest.mark.parametrize("redis_client", [None, bt.FakeRedis], ids=("no-cache", "cache"))
def test_a_2026_27_backtest_reads_held_diets_before_their_readiness_rule_holds(world, redis_client):
    # Opening week: no Diet has its ten games a team, so a cutover would leave
    # every one behind; a reader who asks for 2026-27 still gets its Diets.
    target = world.saved_target()
    world.checks.not_ready.update(DIET_STREAM_KEYS)
    _hold_new_season(world)
    service = world.backtests(redis_client=redis_client and redis_client())

    selected, _ = service.backtest(OWNER, target["id"], season=NEW)
    default, _ = service.backtest(OWNER, target["id"])

    _assert_held_2026_27(selected)
    assert (*_season(default), default["players"][0]["shares"][0]["share"]) == (LAST, "default", 0.42)


def test_a_position_only_2026_27_backtest_reads_held_diets_before_their_readiness_rule_holds(world):
    world.checks.not_ready.update(DIET_STREAM_KEYS)
    _hold_new_season(world)
    target = world.users.create_target(OWNER, opponent="OKC", qualifiers=[bt.WING])
    service = world.backtests(athlete_catalog=bt.FakeCatalog({bt.LEBRON: "Wing"}, season=NEW))

    body, _ = service.backtest(OWNER, target["id"], season=NEW)

    assert (*_season(body), body["published_season"]) == (NEW, "requested", LAST)
    assert _fitting(body) == [bt.LEBRON]
    assert body["games_considered"] == {"played": 1, "kept": 1}


#: Opening week: every team three games in, under the five-game floor a
#: Matchup Score cell is thin at.
OPENING_WEEK_GAMES = 3
SCORES_TEN = {"base": "season_average", "stat": "PTS", "comparator": "at_or_above", "threshold": 10}


def _cut_over_held(world):
    with Session(world.engine) as session:
        held = session.scalars(
            select(PublicationVersion).where(PublicationVersion.status == "candidate")
        ).all()
        session.expunge_all()
    for version in held:
        cut_over_if_held(world.publications, version)


@pytest.mark.parametrize("redis_client", [None, bt.FakeRedis], ids=("no-cache", "cache"))
@pytest.mark.parametrize("qualifier", [CORNER_THREE, SCORES_TEN], ids=("diet", "average"))
@pytest.mark.parametrize("games", [1, OPENING_WEEK_GAMES], ids=("first-game", "opening-week"))
def test_a_2026_27_backtest_fits_players_on_their_opening_week_sample(world, redis_client, qualifier, games):
    # A reader who asks for 2026-27 judges a sample as small as one game from
    # its season_games, rather than finding nobody fits.
    world.checks.not_ready.update(DIET_STREAM_KEYS)
    _hold_new_season(world, games=games)
    target = world.users.create_target(OWNER, opponent="OKC", qualifiers=[qualifier])

    body, _ = world.backtests(redis_client=redis_client and redis_client()).backtest(
        OWNER, target["id"], season=NEW
    )

    assert (*_season(body), _fitting(body)) == (NEW, "requested", [bt.LEBRON])
    lebron = body["players"][0]
    assert (lebron["season_games"], lebron["season_averages"]["PTS"]) == (games, 12.0)


@pytest.mark.parametrize("qualifier", [CORNER_THREE, SCORES_TEN], ids=("diet", "average"))
def test_the_published_season_still_leaves_out_players_under_five_games(world, qualifier):
    world.compose(
        "player_game_logs", LAST, {"rows": _season_logs(LAST, okc_games=2, games=OPENING_WEEK_GAMES)}
    )
    for base, (stream, *_rest) in DIET_STREAMS.items():
        world.compose(stream, LAST, _diet_rows(base, LAST, 0.42, games=OPENING_WEEK_GAMES))
    target = world.users.create_target(OWNER, opponent="OKC", qualifiers=[qualifier])

    body, _ = world.backtests().backtest(OWNER, target["id"])

    assert (*_season(body), _fitting(body)) == (LAST, "default", [])


def test_the_five_game_floor_returns_once_2026_27_is_published(world):
    _hold_new_season(world, games=OPENING_WEEK_GAMES)
    target = world.saved_target()
    service = world.backtests(redis_client=bt.FakeRedis())
    selected, selected_state = service.backtest(OWNER, target["id"], season=NEW)
    _cut_over_held(world)

    published, published_state = service.backtest(OWNER, target["id"], season=NEW)

    assert (selected_state, _fitting(selected)) == ("miss", [bt.LEBRON])
    assert selected["players"][0]["shares"][0]["diet_season"] == NEW
    # Published, the floor makes 2026-27's Diet thin, so 2025-26's decides
    # (crf04/statsplus#417).
    assert (published["published_season"], published_state, _fitting(published)) == (NEW, "miss", [bt.LEBRON])
    assert published["players"][0]["shares"][0]["diet_season"] == LAST


def test_a_five_game_floor_result_is_never_served_to_a_2026_27_backtest(world, monkeypatch):
    # The result the configured floor computed for these held candidates
    # (the build before crf04/statsplus#386, or any season judged at it)
    # finds every 2026-27 Diet thin and fits on 2025-26's; a 2026-27 read at
    # one game must compute its own.
    _hold_new_season(world, games=OPENING_WEEK_GAMES)
    target = world.saved_target()
    redis = bt.FakeRedis()
    with monkeypatch.context() as patched:
        patched.setattr(BacktestSeason, "thinness", lambda _self, settings: settings)
        floor_five, floor_five_state = world.backtests(redis_client=redis).backtest(
            OWNER, target["id"], season=NEW
        )

    selected, selected_state = world.backtests(redis_client=redis).backtest(OWNER, target["id"], season=NEW)

    assert (floor_five_state, _shares(floor_five)) == ("miss", [("shot_zones", 0.42, 0.36, LAST)])
    assert (selected_state, _shares(selected)) == ("miss", [("shot_zones", 0.5, None, NEW)])


#: The Diets' last upload, three days behind the game logs' ``NOW`` cutoff.
DIET_CUTOFF = NOW - timedelta(days=3)


@pytest.mark.parametrize("redis_client", [None, bt.FakeRedis], ids=("no-cache", "cache"))
def test_a_2026_27_backtest_names_each_diet_that_trails_its_game_logs(world, redis_client):
    # AC4 (crf04/statsplus#386): the Backtest serves a Diet held at an older
    # cutoff than its game logs, and says so.
    _hold_new_season(
        world,
        cutoffs={"grouped_shot_types": DIET_CUTOFF, "synergy_play_types": DIET_CUTOFF},
    )
    target = world.saved_target()
    service = world.backtests(redis_client=redis_client and redis_client())

    first, _ = service.backtest(OWNER, target["id"], season=NEW)
    again, _ = service.backtest(OWNER, target["id"], season=NEW)
    default, _ = service.backtest(OWNER, target["id"])

    _assert_held_2026_27(first)
    assert (
        first["lagging_inputs"]
        == again["lagging_inputs"]
        == [
            {
                "stream_key": "grouped_shot_types",
                "coverage_cutoff": "2026-09-30T00:00:00+00:00",
                "game_log_cutoff": "2026-10-03T00:00:00+00:00",
            },
            {
                "stream_key": "synergy_play_types",
                "coverage_cutoff": "2026-09-30T00:00:00+00:00",
                "game_log_cutoff": "2026-10-03T00:00:00+00:00",
            },
        ]
    )
    assert "lagging_inputs" not in default


def test_a_2026_27_backtest_current_with_its_game_logs_names_no_lag(world):
    _hold_new_season(world)
    target = world.saved_target()

    body, _ = world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert body["lagging_inputs"] == []


def test_a_2026_27_preview_names_each_diet_that_trails_its_game_logs(world):
    _hold_new_season(world, cutoffs={"exact_shot_zones": DIET_CUTOFF})

    body = _preview(world, NEW, TonightFits())

    assert body["lagging_inputs"] == [
        {
            "stream_key": "exact_shot_zones",
            "coverage_cutoff": "2026-09-30T00:00:00+00:00",
            "game_log_cutoff": "2026-10-03T00:00:00+00:00",
        },
    ]


@pytest.mark.parametrize("stream", sorted(DIET_STREAM_KEYS))
def test_a_2026_27_backtest_with_no_held_candidate_for_a_diet_is_unavailable_naming_it(world, stream):
    target = world.saved_target()
    world.checks.not_ready.update(DIET_STREAM_KEYS)
    _hold_new_season(world, without={stream})

    with pytest.raises(SeasonUnavailableError, match=f"2026-27.*{stream}") as refused:
        world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert refused.value.public_details == {"season": NEW, "published_season": LAST, "stream": stream}


@pytest.mark.parametrize("redis_client", [None, bt.FakeRedis], ids=("no-cache", "cache"))
@pytest.mark.parametrize("stream", BACKTEST_PUBLICATION_STREAM_KEYS)
def test_a_2026_27_backtest_with_one_stream_refused_is_unavailable_naming_it(world, redis_client, stream):
    target = world.saved_target()
    world.checks.refused[stream] = "publication_checksum_mismatch"
    _hold_new_season(world)
    service = world.backtests(redis_client=redis_client and redis_client())

    with pytest.raises(SeasonUnavailableError, match=f"2026-27.*{stream}") as refused:
        service.backtest(OWNER, target["id"], season=NEW)
    with pytest.raises(SeasonUnavailableError, match=stream):
        service.backtest_all(OWNER, season=NEW)

    assert (refused.value.status_code, refused.value.code) == (503, "season_unavailable")
    assert refused.value.public_details == {"season": NEW, "published_season": LAST, "stream": stream}


def test_held_2026_27_candidates_leave_the_default_on_2025_26(world):
    target = world.saved_target()
    _hold_new_season(world)
    redis = bt.FakeRedis()
    service = world.backtests(redis_client=redis)

    default, default_state = service.backtest(OWNER, target["id"])
    selected, selected_state = service.backtest(OWNER, target["id"], season=NEW)
    again, again_state = service.backtest(OWNER, target["id"])

    assert (default_state, selected_state, again_state) == ("miss", "miss", "hit")
    assert (*_season(default), default["published_season"]) == (LAST, "default", LAST)
    assert default["games_considered"] == {"played": 2, "kept": 2}
    assert default["players"][0]["shares"][0]["share"] == 0.42
    assert again == default
    _assert_held_2026_27(selected)


def test_a_superseded_2026_27_candidate_never_serves_from_the_cache(world):
    target = world.saved_target()
    _hold_new_season(world)
    redis = bt.FakeRedis()
    service = world.backtests(redis_client=redis)

    first, first_state = service.backtest(OWNER, target["id"], season=NEW)
    again, again_state = service.backtest(OWNER, target["id"], season=NEW)
    # A newer game-log composition is the candidate a cutover would move.
    world.compose("player_game_logs", NEW, {"rows": _season_logs(NEW, okc_games=2)}, hold=True)
    newer, newer_state = service.backtest(OWNER, target["id"], season=NEW)

    assert (first_state, again_state, newer_state) == ("miss", "hit", "miss")
    assert again == first
    _assert_held_2026_27(first)
    _assert_held_2026_27(newer, okc_games=2)
    assert len({key for key, _ttl in redis.sets}) == 2


def _supersede_held_shot_zones(world):
    """A newer held shot-zone candidate: LeBron's Corner 3 share 0.5 -> 0.7.

    Tatum keeps 0.1, so the baseline moves (0.5 + 0.1) / 2 = 0.3 -> 0.4.
    The game logs are unchanged.
    """

    world.compose("exact_shot_zones", NEW, _diet_rows("shot_zones", NEW, 0.7), hold=True)


def _assert_superseded_shot_zones(body):
    assert (*_season(body), body["published_season"]) == (NEW, "requested", LAST)
    assert body["games_considered"] == {"played": 1, "kept": 1}
    share = body["players"][0]["shares"][0]
    assert (share["share"], share["league_average_share"]) == (0.7, 0.4)


def test_a_superseded_2026_27_diet_candidate_never_serves_from_the_cache(world):
    target = world.saved_target()
    _hold_new_season(world)
    redis = bt.FakeRedis()
    service = world.backtests(redis_client=redis)

    first, first_state = service.backtest(OWNER, target["id"], season=NEW)
    _supersede_held_shot_zones(world)
    newer, newer_state = service.backtest(OWNER, target["id"], season=NEW)
    again, again_state = service.backtest(OWNER, target["id"], season=NEW)

    assert (first_state, newer_state, again_state) == ("miss", "miss", "hit")
    _assert_held_2026_27(first)
    _assert_superseded_shot_zones(newer)
    assert again == newer


@pytest.mark.parametrize("stream", ["player_game_logs", "exact_shot_zones"])
def test_a_withdrawn_2026_27_candidate_never_serves_from_the_cache(world, stream):
    target = world.saved_target()
    _hold_new_season(world)
    redis = bt.FakeRedis()
    service = world.backtests(redis_client=redis)
    _first, first_state = service.backtest(OWNER, target["id"], season=NEW)
    _listed, listed_state = service.backtest_all(OWNER, season=NEW)

    # A ledger correction withdraws games the candidate was composed from.
    world.checks.withdrawn.add(stream)

    with pytest.raises(SeasonUnavailableError, match=f"2026-27.*{stream}"):
        service.backtest(OWNER, target["id"], season=NEW)
    with pytest.raises(SeasonUnavailableError, match=stream):
        service.backtest_all(OWNER, season=NEW)
    assert (first_state, listed_state) == ("miss", "hit")


def test_a_2026_27_defender_is_validated_against_its_held_game_logs(world):
    """Tatum played for OKC in 2026-27 only; Embiid in 2025-26 only."""

    _hold_new_season(world)
    tatum, embiid = _defender(bt.TATUM), _defender(bt.EMBIID)

    assert _draft(world, NEW, tatum)["conditions"]["defender"]["player_id"] == bt.TATUM
    assert _draft(world, None, embiid)["conditions"]["defender"]["player_id"] == bt.EMBIID
    with pytest.raises(InvalidInputError, match="defender must appear"):
        _draft(world, NEW, embiid)
    with pytest.raises(InvalidInputError, match="defender must appear"):
        _draft(world, None, tatum)
    world.checks.withdrawn.add("player_game_logs")
    with pytest.raises(SeasonUnavailableError, match="2026-27.*player_game_logs"):
        _draft(world, NEW, tatum)


def test_2026_27_season_minutes_list_its_held_opponent_roster(world):
    _hold_new_season(world)

    assert _minutes(world, NEW) == {
        "season": NEW,
        "season_reason": "requested",
        "published_season": LAST,
        "players": [
            {"player_id": bt.TATUM, "name": "Jayson Tatum", "games_played": 1, "average_minutes": 34.0},
        ],
    }


class TonightsMatchup:
    """Tonight's Matchup, recording the season and the generation it was composed in."""

    def __init__(self):
        self.calls = []

    def get_matchup_from_snapshot(self, *, game_id, publication_snapshot, injuries, season):
        self.calls.append(
            (
                game_id,
                season,
                {key: (read.season, read.status) for key, read in publication_snapshot.reads.items()},
            )
        )
        return res._matchup()


def test_a_2026_27_preview_reads_its_held_candidates_and_counts_tonights_fits_in_2026_27(world):
    """The Lab's and MCP ``backtest_draft_target``'s read (crf04/statsplus-backend#727)."""

    _hold_new_season(world)
    matchups = TonightsMatchup()
    draft = world.users.validate_target_draft(opponent="OKC", qualifiers=[CORNER_THREE], season=NEW)

    body = TargetPreviewService(
        backtests=world.backtests(),
        resolutions=TargetResolutionService(targets=object(), slates=res.FakeSlate(), matchups=matchups),
        matchups=matchups,
        injuries=None,
        settings=world.settings,
        publication_reader=world.reader,
    ).preview(draft, season=NEW)

    _assert_held_2026_27(body)
    # Corner Sniper's 0.4 share fits; Rim Runner's 0.1 does not.
    assert (body["today"]["game"]["game_id"], body["today"]["fit_count"]) == (res.GAME_ID, 1)
    [(game_id, season, reads)] = matchups.calls
    assert (game_id, season) == (res.GAME_ID, NEW)
    # Tonight's Matchup reads the 2026-27 held candidates, never 2025-26's.
    assert {key: reads[key] for key in BACKTEST_PUBLICATION_STREAM_KEYS} == {
        "player_game_logs": (NEW, "candidate"),
        "exact_shot_zones": (NEW, "candidate"),
        "grouped_shot_types": (NEW, "candidate"),
        "player_assist_locations": (NEW, "candidate"),
        "synergy_play_types": (NEW, "candidate"),
    }
    assert set(reads) == set(PREVIEW_PUBLICATION_STREAM_KEYS)
    assert [
        (entry["stream_key"], entry["season"], entry["status"])
        for entry in body["provenance"]["generation"]
        if entry["stream_key"] in BACKTEST_PUBLICATION_STREAM_KEYS
    ] == [
        ("exact_shot_zones", NEW, "candidate"),
        ("grouped_shot_types", NEW, "candidate"),
        ("player_assist_locations", NEW, "candidate"),
        ("player_game_logs", NEW, "candidate"),
        ("synergy_play_types", NEW, "candidate"),
    ]


def test_last_season_reads_its_own_retained_generation_after_the_new_one_activates(
    world,
):
    target = world.saved_target()
    _activate_new_season(world)

    body, _ = world.backtests().backtest(OWNER, target["id"], season=LAST)

    # Last season's shares, games, and averages throughout: LeBron fitted
    # Corner 3 in 2025-26 and played OKC twice, while 2026-27's Diet does not
    # fit him at all and he played OKC once.
    assert _season(body) == (LAST, "requested")
    assert _fitting(body) == [bt.LEBRON]
    assert body["games_considered"] == {"played": 2, "kept": 2}
    lebron = body["players"][0]
    assert lebron["shares"][0]["share"] == 0.42
    assert lebron["shares"][0]["league_average_share"] == 0.36
    assert lebron["season_averages"]["PTS"] == 30.0
    assert lebron["season_games"] == 5
    assert [game["stats"]["PTS"] for game in lebron["games"]] == [30.0, 30.0]


#: One Qualifier on every Diet Base.
EVERY_BASE = [CORNER_THREE, bt.TRANSITION, bt.SHOT_TYPE, bt.ASSIST]


def test_every_diet_base_reads_last_seasons_retained_shares_and_baselines(world):
    target = world.users.create_target(OWNER, opponent="OKC", qualifiers=EVERY_BASE)
    _activate_new_season(world)

    body, _ = world.backtests().backtest(OWNER, target["id"], season=LAST)

    assert _fitting(body) == [bt.LEBRON]
    assert [
        (share["base"], share["share"], share["league_average_share"])
        for share in body["players"][0]["shares"]
    ] == [
        ("shot_zones", 0.42, 0.36),
        ("play_types", 0.5, 0.4),
        ("shot_types", 0.5, 0.4),
        ("assist_locations", 0.5, 0.4),
    ]


def test_a_pin_behind_the_live_pointer_reads_its_published_season_retained(world):
    _activate_new_season(world)
    _pin(world, LAST)
    target = world.saved_target()
    service = world.backtests()

    body, _ = service.backtest(OWNER, target["id"])
    ahead, _ = service.backtest(OWNER, target["id"], season=NEW)

    assert _season(body) == (LAST, "default")
    assert _fitting(body) == [bt.LEBRON]
    # A season ahead of the pin is still requestable, read retained.
    assert (*_season(ahead), ahead["published_season"]) == (NEW, "requested", LAST)
    assert ahead["games_considered"] == {"played": 1, "kept": 1}


def test_a_default_pinned_behind_every_live_stream_is_cached_on_its_retained_rows(world):
    _activate_new_season(world)
    _pin(world, LAST)
    target = world.saved_target()
    service = world.backtests(redis_client=bt.FakeRedis())

    first, first_state = service.backtest(OWNER, target["id"])
    again, again_state = service.backtest(OWNER, target["id"])

    assert (first_state, again_state) == ("miss", "hit")
    assert (*_season(again), again["published_season"]) == (LAST, "default", LAST)
    assert again["games_considered"] == {"played": 2, "kept": 2}
    assert again["players"][0]["shares"][0]["share"] == 0.42
    assert again == first


@pytest.mark.parametrize("season", ["2024-25", "2027-28", "2025-2026", "26-27", "", 2025])
@pytest.mark.parametrize("published", [LAST, NEW])
def test_a_season_outside_the_supported_pair_is_refused(world, season, published):
    target = world.saved_target()
    if published == NEW:
        _activate_new_season(world)

    with pytest.raises(InvalidInputError, match="season must be 2025-26 or 2026-27"):
        world.backtests().backtest(OWNER, target["id"], season=season)


# --- unavailable is not empty -----------------------------------------------


@pytest.mark.parametrize("stream", BACKTEST_PUBLICATION_STREAM_KEYS)
def test_a_stream_the_season_does_not_retain_is_season_unavailable(world, stream):
    target = world.saved_target()
    _activate_new_season(world)
    world.revoke(stream, LAST)
    service = world.backtests()

    with pytest.raises(SeasonUnavailableError, match=f"2025-26.*{stream}") as refused:
        service.backtest(OWNER, target["id"], season=LAST)

    assert (refused.value.status_code, refused.value.code) == (503, "season_unavailable")
    # The published season reads its live pointer and is unaffected; with
    # the Diets switched, it is also the default.
    assert _season(service.backtest(OWNER, target["id"], season=NEW)[0]) == (NEW, "requested")
    assert _season(service.backtest(OWNER, target["id"])[0]) == (NEW, "default")


@pytest.mark.parametrize("column", ["revoked_at", "retired_at"])
def test_a_withdrawn_latest_row_falls_back_to_the_seasons_earlier_retained_row(world, column):
    world.compose("player_game_logs", LAST, {"rows": _season_logs(LAST, okc_games=1)})
    target = world.saved_target()
    _activate_new_season(world)
    service = world.backtests()
    assert service.backtest(OWNER, target["id"], season=LAST)[0]["games_considered"] == {
        "played": 1,
        "kept": 1,
    }

    world.revoke("player_game_logs", LAST, column=column)

    assert service.backtest(OWNER, target["id"], season=LAST)[0]["games_considered"] == {
        "played": 2,
        "kept": 2,
    }


@pytest.mark.parametrize("redis_client", [None, bt.FakeRedis], ids=("no-cache", "cache"))
def test_a_published_season_stream_with_no_publication_is_season_unavailable(world, redis_client):
    """2026-27 game logs activate before any 2026-27 Diet stream."""

    target = world.saved_target()
    world.compose("player_game_logs", NEW, {"rows": _season_logs(NEW, okc_games=1)})
    service = world.backtests(redis_client=redis_client and redis_client())

    with pytest.raises(SeasonUnavailableError, match="2026-27.*exact_shot_zones"):
        service.backtest(OWNER, target["id"], season=NEW)
    with pytest.raises(SeasonUnavailableError, match="2026-27.*exact_shot_zones"):
        service.backtest_all(OWNER, season=NEW)
    # The 2025-26 default reads its retained Publications and is unaffected.
    assert _season(service.backtest(OWNER, target["id"])[0]) == (LAST, "default")
    assert _season(service.backtest_all(OWNER)[0]) == (LAST, "default")


#: A Corner 3 Qualifier both seasons' LeBron clears (0.42 and 0.1).
ANY_CORNER_THREE = {**CORNER_THREE, "threshold": 0.05}


def _moved_off_the_season(world):
    """exact_shot_zones moves back to 2025-26 after 2026-27 activated."""

    _activate_new_season(world)
    world.publish_diet("exact_shot_zones", LAST, corner_three=0.42)


def _assert_new_seasons_lebron(body):
    """2026-27's retained shares and baseline, and its live games."""

    assert _season(body) == (NEW, "requested")
    assert _fitting(body) == [bt.LEBRON]
    lebron = body["players"][0]
    assert lebron["shares"][0]["share"] == 0.1
    assert lebron["shares"][0]["league_average_share"] == 0.1
    assert lebron["season_averages"]["PTS"] == 12.0
    assert [game["stats"]["PTS"] for game in lebron["games"]] == [12.0]


def test_a_published_stream_moved_off_the_season_reads_its_retained_row(world):
    _moved_off_the_season(world)
    target = world.users.create_target(OWNER, opponent="OKC", qualifiers=[ANY_CORNER_THREE])
    redis = bt.FakeRedis()

    body, state = world.backtests(redis_client=redis).backtest(OWNER, target["id"], season=NEW)

    _assert_new_seasons_lebron(body)
    # Live and retained reads together have no single Generation to key on.
    assert (state, redis.sets) == ("bypass", [])


# --- the result cache -------------------------------------------------------


def test_the_retained_cache_key_ignores_new_live_publications_and_follows_revocation(
    world,
):
    world.compose("player_game_logs", LAST, {"rows": _season_logs(LAST, okc_games=1)})
    target = world.saved_target()
    _activate_new_season(world)
    redis = bt.FakeRedis()
    service = world.backtests(redis_client=redis)

    first, first_state = service.backtest(OWNER, target["id"], season=LAST)
    # A nightly 2026-27 publication moves the live pointer, not 2025-26.
    world.compose("player_game_logs", NEW, {"rows": _season_logs(NEW, okc_games=2)})
    again, again_state = service.backtest(OWNER, target["id"], season=LAST)
    # Revoking the 2025-26 row that served moves the season to its earlier
    # retained row: a different Generation, so a different key.
    world.revoke("player_game_logs", LAST)
    revoked, revoked_state = service.backtest(OWNER, target["id"], season=LAST)

    assert (first_state, again_state, revoked_state) == ("miss", "hit", "miss")
    assert again == first
    assert next(key for key, _ttl in redis.sets) != [key for key, _ttl in redis.sets][1]
    assert len(redis.sets) == 2
    assert first["games_considered"] == {"played": 1, "kept": 1}
    assert revoked["games_considered"] == {"played": 2, "kept": 2}


def test_a_hit_reports_the_requests_own_season_reason(world):
    target = world.saved_target()
    _pin(world, NEW)
    redis = bt.FakeRedis()
    service = world.backtests(redis_client=redis)

    requested, requested_state = service.backtest(OWNER, target["id"], season=LAST)
    default, default_state = service.backtest(OWNER, target["id"])
    batch, batch_state = service.backtest_all(OWNER)

    assert (requested_state, default_state, batch_state) == ("miss", "hit", "hit")
    assert default == {**requested, "season_reason": "default"}
    assert _season(batch) == (LAST, "default")
    assert batch["backtests"] == [{"target_id": target["id"], "status": "ok", "backtest": default}]


def test_the_batch_resolves_the_season_once_for_every_target(world, monkeypatch):
    target = world.saved_target()
    world.users.create_target(OWNER, opponent="BOS", qualifiers=[bt.LOW_RIM])
    _open_new_season(world)
    redis = bt.FakeRedis()
    service = world.backtests(redis_client=redis)
    single, _ = service.backtest(OWNER, target["id"], season=LAST)
    resolutions = []
    resolve = service.seasons.resolve
    monkeypatch.setattr(
        service.seasons,
        "resolve",
        lambda *args, **kwargs: resolutions.append(args) or resolve(*args, **kwargs),
    )

    body, state = service.backtest_all(OWNER, season=LAST)
    default, _ = service.backtest_all(OWNER)
    with pytest.raises(SeasonUnavailableError, match="2026-27"):
        service.backtest_all(OWNER, season=NEW)

    assert resolutions == [(LAST,), (None,), (NEW,)]
    assert state == "miss"
    assert _season(body) == (LAST, "requested")
    assert body["backtests"][1] == {"target_id": target["id"], "status": "ok", "backtest": single}
    assert body["backtests"][0]["status"] == "uncached"
    # The Diets trail, so the default is 2025-26 and the requested read's
    # entry serves it too.
    assert _season(default) == (LAST, "default")
    assert default["backtests"][1] == {
        "target_id": target["id"],
        "status": "ok",
        "backtest": {**single, "season_reason": "default"},
    }


@pytest.mark.parametrize("redis_client", [None, bt.FakeRedis], ids=("no-cache", "cache"))
def test_the_batch_refuses_an_unretained_or_invalid_season(world, redis_client):
    world.saved_target()
    _activate_new_season(world)
    world.revoke("synergy_play_types", LAST)
    service = world.backtests(redis_client=redis_client and redis_client())

    with pytest.raises(SeasonUnavailableError, match="synergy_play_types"):
        service.backtest_all(OWNER, season=LAST)
    with pytest.raises(InvalidInputError):
        service.backtest_all(OWNER, season="2024-25")


# --- Defender Conditions ----------------------------------------------------


def _defender(player_id):
    return {
        "defender": {"player_id": player_id, "comparator": "at_least", "minutes": 20},
        "from": None,
        "to": None,
        "player_minutes": None,
    }


def _draft(world, season, conditions):
    return world.users.validate_target_draft(
        opponent="OKC", qualifiers=[CORNER_THREE], conditions=conditions, season=season
    )


def test_a_defender_is_validated_against_the_backtests_season(world):
    """Embiid played for OKC last season only; LeBron never did."""

    _open_new_season(world)
    embiid = _defender(bt.EMBIID)

    for season in (None, LAST):
        assert _draft(world, season, embiid)["conditions"]["defender"]["player_id"] == bt.EMBIID
    with pytest.raises(InvalidInputError, match="defender must appear"):
        _draft(world, NEW, embiid)
    with pytest.raises(InvalidInputError, match="defender must appear"):
        _draft(world, LAST, _defender(bt.LEBRON))
    with pytest.raises(InvalidInputError, match="season must be"):
        _draft(world, "2024-25", embiid)


def test_a_preview_rechecks_its_defender_in_the_generation_it_captured(world):
    """A 2025-26 game-log correction without Embiid lands between the two."""

    draft = world.users.validate_target_draft(
        opponent="OKC", qualifiers=[CORNER_THREE], conditions=_defender(bt.EMBIID)
    )
    world.compose("player_game_logs", LAST, {"rows": _season_logs(LAST, okc_games=0)})

    with pytest.raises(InvalidInputError, match="defender must appear"):
        TargetPreviewService(
            backtests=world.backtests(),
            resolutions=NoTonight(),
            matchups=object(),
            injuries=None,
            settings=world.settings,
            publication_reader=world.reader,
        ).preview(draft)


def test_a_saved_targets_defender_follows_the_default_season(world):
    _open_new_season(world)

    saved = world.saved_target(conditions=_defender(bt.EMBIID))

    body, _ = world.backtests().backtest(OWNER, saved["id"])
    assert _season(body) == (LAST, "default")
    # Embiid logged 34 minutes in both OKC games LeBron played.
    assert body["games_considered"] == {"played": 2, "kept": 2}


# --- the Lab preview ----------------------------------------------------------


class NoTonight:
    """A past season says nothing about tonight, so nothing reads it."""

    def today_with_sources(self, *_args, **_kwargs):
        raise AssertionError("a past-season preview has no today")


def _preview(world, season, resolutions=None):
    draft = world.users.validate_target_draft(opponent="OKC", qualifiers=[CORNER_THREE], season=season)
    return TargetPreviewService(
        backtests=world.backtests(),
        resolutions=resolutions or NoTonight(),
        matchups=object(),
        injuries=None,
        settings=world.settings,
        publication_reader=world.reader,
    ).preview(draft, season=season)


def test_a_past_season_preview_reads_that_season_and_has_no_today(world):
    _activate_new_season(world)

    body = _preview(world, LAST)

    assert _season(body) == (LAST, "requested")
    assert _fitting(body) == [bt.LEBRON]
    assert body["today"] is None
    # The provenance names the retained 2025-26 Publications the Backtest
    # read, and no source: no Slate is read for a past season.
    assert [
        (entry["stream_key"], entry["season"], entry["status"]) for entry in body["provenance"]["generation"]
    ] == [
        ("exact_shot_zones", LAST, "retained"),
        ("grouped_shot_types", LAST, "retained"),
        ("player_assist_locations", LAST, "retained"),
        ("player_game_logs", LAST, "retained"),
        ("synergy_play_types", LAST, "retained"),
    ]
    assert body["provenance"]["sources"] == {}


def test_a_default_preview_has_no_today_once_2026_27_is_published(world):
    _open_new_season(world)

    body = _preview(world, None)

    assert (*_season(body), body["published_season"]) == (LAST, "default", NEW)
    assert _fitting(body) == [bt.LEBRON]
    assert body["today"] is None


class TonightFits:
    def today_with_sources(self, *_args, **_kwargs):
        return {"fit_count": 1}, {}, []


def test_a_default_preview_of_the_published_2025_26_reads_today(world):
    draft = world.users.validate_target_draft(opponent="OKC", qualifiers=[CORNER_THREE])

    body = TargetPreviewService(
        backtests=world.backtests(),
        resolutions=TonightFits(),
        matchups=object(),
        injuries=None,
        settings=world.settings,
        publication_reader=world.reader,
    ).preview(draft)

    assert (*_season(body), body["published_season"]) == (LAST, "default", LAST)
    assert body["today"] == {"fit_count": 1}


def test_a_published_preview_reading_a_retained_stream_has_no_today(world):
    _moved_off_the_season(world)
    draft = world.users.validate_target_draft(opponent="OKC", qualifiers=[ANY_CORNER_THREE])

    body = TargetPreviewService(
        backtests=world.backtests(),
        resolutions=NoTonight(),
        matchups=object(),
        injuries=None,
        settings=world.settings,
        publication_reader=world.reader,
    ).preview(draft, season=NEW)

    _assert_new_seasons_lebron(body)
    assert body["today"] is None
    # Only the Backtest's streams, one of them retained: the preview's
    # Matchup-only streams were captured but nothing read them.
    assert [
        (entry["stream_key"], entry["season"], entry["status"]) for entry in body["provenance"]["generation"]
    ] == [
        ("exact_shot_zones", NEW, "retained"),
        ("grouped_shot_types", NEW, "active"),
        ("player_assist_locations", NEW, "active"),
        ("player_game_logs", NEW, "active"),
        ("synergy_play_types", NEW, "active"),
    ]
    assert body["provenance"]["sources"] == {}


def test_a_default_preview_pinned_behind_live_game_logs_reads_its_diets_live(world):
    """2026-27's game logs activate while the pin holds 2025-26: only they are retained."""

    _open_new_season(world)
    _pin(world, LAST)

    body = _preview(world, None)

    assert (*_season(body), body["published_season"]) == (LAST, "default", LAST)
    assert _fitting(body) == [bt.LEBRON]
    assert body["games_considered"] == {"played": 2, "kept": 2}
    assert body["today"] is None
    assert [
        (entry["stream_key"], entry["season"], entry["status"]) for entry in body["provenance"]["generation"]
    ] == [
        ("exact_shot_zones", LAST, "active"),
        ("grouped_shot_types", LAST, "active"),
        ("player_assist_locations", LAST, "active"),
        ("player_game_logs", LAST, "retained"),
        ("synergy_play_types", LAST, "active"),
    ]


def test_a_preview_of_an_unretained_season_is_unavailable(world):
    _activate_new_season(world)
    world.revoke("exact_shot_zones", LAST)

    with pytest.raises(SeasonUnavailableError, match="exact_shot_zones"):
        _preview(world, LAST)


# --- the retained reader ----------------------------------------------------


def test_a_retained_capture_is_labelled_and_keyed_apart_from_the_live_one(world):
    _activate_new_season(world)
    keys = BACKTEST_PUBLICATION_STREAM_KEYS

    retained = world.reader.retained_snapshot(keys, season=LAST)
    live_mismatch = world.reader.snapshot(keys, season=LAST)

    assert {read.status for read in retained.reads.values()} == {"retained"}
    assert all(read.season == LAST for read in retained.reads.values())
    assert {read.unavailable_reason for read in live_mismatch.reads.values()} == {
        "publication_season_mismatch"
    }
    # A Diet baseline or season summary cached under the live capture's
    # generation can never be served to the retained one.
    assert retained.generation != live_mismatch.generation
    assert [key for key, _ in retained.retained_history] == sorted(keys)


def test_a_season_with_no_history_reads_missing(world):
    retained = world.reader.retained_snapshot(("player_game_logs",), season=NEW)

    read = retained.read("player_game_logs")
    assert (read.status, read.unavailable_reason) == ("missing", "retained_publication_missing")
    assert retained.retained_history == (("player_game_logs", None),)


# --- HTTP -------------------------------------------------------------------


@pytest.fixture
def served(world, dependencies):
    _activate_new_season(world)
    world.revoke("grouped_shot_types", LAST)
    dependencies.user_service = world.users
    dependencies.target_backtest_service = world.backtests()
    return world


@pytest.mark.parametrize(
    "path",
    ["/api/user/targets/{id}/backtest", "/api/user/targets/backtests"],
)
def test_the_get_routes_take_season_as_a_query_parameter(client, authenticate, served, path):
    target = served.saved_target()
    url = path.format(id=target["id"])

    invalid = client.get(url, query_string={"season": "2024-25"}, headers=authenticate())
    unavailable = client.get(url, query_string={"season": LAST}, headers=authenticate())
    default = client.get(url, headers=authenticate())
    ahead = client.get(url, query_string={"season": NEW}, headers=authenticate())

    assert invalid.status_code == 400
    assert invalid.get_json()["error"] == {
        "code": "invalid_input",
        "message": "season must be 2025-26 or 2026-27.",
    }
    # The Diets serve 2026-27, so the omitted season is 2026-27.
    assert default.status_code == 200
    assert _season(default.get_json()) == (NEW, "default")
    assert unavailable.status_code == 503
    assert unavailable.get_json() == {
        "error": {
            "code": "season_unavailable",
            "message": (
                "The 2025-26 season is unavailable: no retained grouped_shot_types "
                "Publication can be read."
            ),
            "details": {
                "season": LAST,
                "published_season": NEW,
                "stream": "grouped_shot_types",
            },
        }
    }
    assert ahead.status_code == 200
    assert _season(ahead.get_json()) == (NEW, "requested")


def test_the_preview_route_takes_season_in_its_body(client, authenticate, served, dependencies):
    dependencies.target_preview_service = TargetPreviewService(
        backtests=dependencies.target_backtest_service,
        resolutions=NoTonight(),
        matchups=object(),
        injuries=None,
        settings=served.settings,
        publication_reader=served.reader,
    )
    body = {"opponent": "OKC", "qualifiers": [CORNER_THREE]}

    invalid = client.post(
        "/api/user/targets/preview", json={**body, "season": "2024-25"}, headers=authenticate()
    )
    unavailable = client.post(
        "/api/user/targets/preview", json={**body, "season": LAST}, headers=authenticate()
    )

    assert invalid.status_code == 400
    assert invalid.get_json()["error"]["code"] == "invalid_input"
    assert unavailable.status_code == 503
    assert unavailable.get_json()["error"]["code"] == "season_unavailable"


# --- season minutes (defender roster) ----------------------------------------


def _minutes(world, season=None):
    from app.services.target_season_minutes import TargetSeasonMinutesService

    return TargetSeasonMinutesService(
        player_logs=world.logs, settings=world.settings, publication_reader=world.reader
    ).get("okc", season=season)


def test_season_minutes_list_last_seasons_opponent_roster_from_retained_rows(world):
    """Embiid played for OKC only in 2025-26; 2026-27's OKC fielded nobody logged."""

    _activate_new_season(world)

    assert _minutes(world, LAST) == {
        "season": LAST,
        "season_reason": "requested",
        "published_season": NEW,
        "players": [
            {"player_id": bt.EMBIID, "name": "Joel Embiid", "games_played": 2, "average_minutes": 34.0},
        ],
    }
    assert _minutes(world, NEW) == {
        "season": NEW,
        "season_reason": "requested",
        "published_season": NEW,
        "players": [],
    }


@pytest.mark.parametrize("activate", [False, True], ids=("pinned-ahead", "games"))
def test_season_minutes_follow_the_backtests_default(world, activate):
    _pin(world, NEW)
    if activate:
        _open_new_season(world)

    body = _minutes(world)

    assert (body["season"], body["season_reason"], body["published_season"]) == (LAST, "default", NEW)
    assert [player["player_id"] for player in body["players"]] == [bt.EMBIID]


def test_season_minutes_refuse_an_unretained_or_invalid_season(world):
    _open_new_season(world)
    world.revoke("player_game_logs", LAST)

    with pytest.raises(SeasonUnavailableError, match="player_game_logs") as refused:
        _minutes(world, LAST)
    assert refused.value.public_details == {
        "season": LAST,
        "published_season": NEW,
        "stream": "player_game_logs",
    }
    with pytest.raises(SeasonUnavailableError, match="player_game_logs"):
        _minutes(world)
    with pytest.raises(InvalidInputError, match="season must be 2025-26 or 2026-27"):
        _minutes(world, "2024-25")


def test_the_season_minutes_route_takes_season_as_a_query_parameter(
    client, authenticate, world, dependencies
):
    from app.services.target_season_minutes import TargetSeasonMinutesService

    _open_new_season(world)
    dependencies.target_season_minutes_service = TargetSeasonMinutesService(
        player_logs=world.logs, settings=world.settings, publication_reader=world.reader
    )
    url = "/api/teams/OKC/season-minutes"

    past = client.get(url, query_string={"season": LAST}, headers=authenticate())
    invalid = client.get(url, query_string={"season": "2024-25"}, headers=authenticate())
    default = client.get(url, headers=authenticate())

    assert past.status_code == 200
    assert (past.get_json()["season"], past.get_json()["season_reason"]) == (LAST, "requested")
    assert [player["player_id"] for player in past.get_json()["players"]] == [bt.EMBIID]
    assert default.get_json() == {**past.get_json(), "season_reason": "default"}
    assert invalid.status_code == 400
    assert invalid.get_json()["error"]["code"] == "invalid_input"


# --- published_season and refusal metadata ----------------------------------


def test_every_backtest_body_names_the_published_season(world):
    target = world.saved_target()
    _activate_new_season(world)
    redis = bt.FakeRedis()
    service = world.backtests(redis_client=redis)

    miss, _ = service.backtest(OWNER, target["id"], season=LAST)
    hit, _ = service.backtest(OWNER, target["id"], season=LAST)
    batch, _ = service.backtest_all(OWNER, season=LAST)
    default, _ = service.backtest(OWNER, target["id"])
    ahead, _ = service.backtest(OWNER, target["id"], season=NEW)

    assert [
        (body["season"], body["season_reason"], body["published_season"])
        for body in (miss, hit, batch, batch["backtests"][0]["backtest"], default, ahead)
    ] == [
        (LAST, "requested", NEW),
        (LAST, "requested", NEW),
        (LAST, "requested", NEW),
        (LAST, "requested", NEW),
        (NEW, "default", NEW),
        (NEW, "requested", NEW),
    ]


def test_a_2026_27_refusal_tells_the_client_the_published_season(world):
    """2026-27 game logs activate before its Diet streams."""

    target = world.saved_target()
    world.compose("player_game_logs", NEW, {"rows": _season_logs(NEW, okc_games=1)})

    with pytest.raises(SeasonUnavailableError) as refused:
        world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert refused.value.public_details == {
        "season": NEW,
        "published_season": NEW,
        "stream": "exact_shot_zones",
    }


def _drop_live_game_log_projection(world):
    """The live 2026-27 game-log Publication exists but cannot be read."""

    with world.engine.begin() as connection:
        connection.execute(
            text(
                "DELETE FROM publication_player_game_logs WHERE publication_id = "
                "(SELECT active_publication_id FROM publication_pointers "
                "WHERE stream_key = 'player_game_logs')"
            )
        )


@pytest.mark.parametrize("redis_client", [None, bt.FakeRedis], ids=("no-cache", "cache"))
def test_an_unreadable_live_stream_is_season_unavailable_not_empty(
    client, authenticate, world, dependencies, redis_client
):
    from app.services.target_season_minutes import TargetSeasonMinutesService

    target = world.saved_target()
    _activate_new_season(world)
    dependencies.user_service = world.users
    dependencies.target_backtest_service = world.backtests(redis_client=redis_client and redis_client())
    # With the cache on, both seasons' entries are warm before the loss.
    for season in (None, NEW, LAST):
        dependencies.target_backtest_service.backtest(OWNER, target["id"], season=season)
    _drop_live_game_log_projection(world)
    dependencies.target_season_minutes_service = TargetSeasonMinutesService(
        player_logs=world.logs, settings=world.settings, publication_reader=world.reader
    )
    expected = {"season": NEW, "published_season": NEW, "stream": "player_game_logs"}

    for url in (
        f"/api/user/targets/{target['id']}/backtest",
        "/api/user/targets/backtests",
        "/api/teams/OKC/season-minutes",
    ):
        response = client.get(url, query_string={"season": NEW}, headers=authenticate())
        assert response.status_code == 503, url
        assert response.get_json()["error"]["code"] == "season_unavailable"
        assert response.get_json()["error"]["details"] == expected
        # With the Diets switched, the default is 2026-27: refused alike.
        default = client.get(url, headers=authenticate())
        assert default.status_code == 503, url
        assert default.get_json()["error"]["details"] == expected
    # Requested explicitly, 2025-26 is the same retained read.
    past = client.get(
        f"/api/user/targets/{target['id']}/backtest",
        query_string={"season": LAST},
        headers=authenticate(),
    )
    assert past.status_code == 200


def test_a_preview_names_its_season_reason_and_published_season(world):
    _pin(world, NEW)

    default = _preview(world, None)
    requested = _preview(world, LAST)

    assert [
        (body["season"], body["season_reason"], body["published_season"]) for body in (default, requested)
    ] == [(LAST, "default", NEW), (LAST, "requested", NEW)]


@pytest.mark.parametrize("season", [None, 2025, ["2025-26"], {"season": "2025-26"}])
def test_an_explicit_preview_season_that_is_not_a_season_string_is_refused(
    client, authenticate, served, dependencies, season
):
    dependencies.target_preview_service = TargetPreviewService(
        backtests=dependencies.target_backtest_service,
        resolutions=NoTonight(),
        matchups=object(),
        injuries=None,
        settings=served.settings,
        publication_reader=served.reader,
    )
    body = {"opponent": "OKC", "qualifiers": [CORNER_THREE]}

    refused = client.post(
        "/api/user/targets/preview", json={**body, "season": season}, headers=authenticate()
    )

    assert refused.status_code == 400
    assert refused.get_json()["error"]["code"] == "invalid_input"


class IdleTonight:
    def today_with_sources(self, *_args, **_kwargs):
        return None, {}, []


def test_an_omitted_preview_season_alone_applies_the_default(client, authenticate, served, dependencies):
    dependencies.target_preview_service = TargetPreviewService(
        backtests=dependencies.target_backtest_service,
        resolutions=IdleTonight(),
        matchups=object(),
        injuries=None,
        settings=served.settings,
        publication_reader=served.reader,
    )

    response = client.post(
        "/api/user/targets/preview",
        json={"opponent": "OKC", "qualifiers": [CORNER_THREE]},
        headers=authenticate(),
    )
    ahead = client.post(
        "/api/user/targets/preview",
        json={"opponent": "OKC", "qualifiers": [CORNER_THREE], "season": NEW},
        headers=authenticate(),
    )

    # The Diets serve 2026-27, so the default is 2026-27, which ``served``
    # can read though 2025-26 cannot.
    assert response.status_code == 200
    assert _season(response.get_json()) == (NEW, "default")
    assert ahead.status_code == 200
    assert _season(ahead.get_json()) == (NEW, "requested")


@pytest.mark.parametrize("redis_client", [None, bt.FakeRedis], ids=("no-cache", "cache"))
def test_an_unreadable_retained_stream_is_season_unavailable_even_when_cached(
    client, authenticate, world, dependencies, redis_client
):
    """2025-26's retained game-log Publication loses its projection."""

    target = world.saved_target()
    _activate_new_season(world)
    dependencies.user_service = world.users
    dependencies.target_backtest_service = world.backtests(redis_client=redis_client and redis_client())
    dependencies.target_backtest_service.backtest(OWNER, target["id"], season=LAST)
    with world.engine.begin() as connection:
        connection.execute(
            text(
                "DELETE FROM publication_player_game_logs WHERE publication_id = "
                "(SELECT publication_id FROM publication_pointer_history "
                "WHERE stream_key = 'player_game_logs' AND season = :season "
                "ORDER BY fence DESC LIMIT 1)"
            ),
            {"season": LAST},
        )

    for url in (
        f"/api/user/targets/{target['id']}/backtest",
        "/api/user/targets/backtests",
    ):
        response = client.get(url, query_string={"season": LAST}, headers=authenticate())
        assert response.status_code == 503, url
        assert response.get_json()["error"]["details"] == {
            "season": LAST,
            "published_season": NEW,
            "stream": "player_game_logs",
        }


# --- creating a Target with a season --------------------------------------------


def _new_season_only_defender(world):
    """Tatum fields for OKC in 2026-27 and never did in 2025-26."""

    rows = _season_logs(NEW, okc_games=1)
    rows.append(
        {
            **_log(bt.TATUM, "Jayson Tatum", NEW, "0022600000", date(2026, 10, 22), bt.BOS, "BOS"),
            "team_id": bt.OKC,
            "team_tricode": "OKC",
            "is_home": False,
        }
    )
    world.compose("player_game_logs", NEW, {"rows": rows})


def _create(client, authenticate, **extra):
    body = {
        "opponent": "OKC",
        "qualifiers": [CORNER_THREE],
        "conditions": _defender(bt.TATUM),
        **extra,
    }
    return client.post("/api/user/targets", json=body, headers=authenticate())


def test_a_target_creates_with_the_season_its_defender_played_in(client, authenticate, served):
    _new_season_only_defender(served)

    refused = _create(client, authenticate, season=LAST)
    created = _create(client, authenticate)

    assert refused.status_code == 400
    assert refused.get_json()["error"]["code"] == "invalid_input"
    assert "defender must appear" in refused.get_json()["error"]["message"]
    assert created.status_code == 201
    target = created.get_json()["target"]
    assert target["conditions"]["defender"]["player_id"] == bt.TATUM
    assert "season" not in target
    assert "season" not in created.get_json()
    listed = client.get("/api/user/targets", headers=authenticate()).get_json()["targets"]
    assert [("season" in item) for item in listed] == [False]


def test_a_season_does_not_widen_a_defender_to_the_wrong_season(client, authenticate, served):
    """Embiid played for OKC in 2025-26 only; the default is 2026-27."""

    _new_season_only_defender(served)
    embiid = {"opponent": "OKC", "qualifiers": [CORNER_THREE], "conditions": _defender(bt.EMBIID)}

    past = client.post("/api/user/targets", json={**embiid, "season": LAST}, headers=authenticate())
    default = client.post("/api/user/targets", json=embiid, headers=authenticate())

    assert past.status_code == 201
    assert default.status_code == 400
    assert "defender must appear" in default.get_json()["error"]["message"]


@pytest.mark.parametrize("season", [None, 2025, "2024-25", "garbage"])
@pytest.mark.parametrize("with_defender", [True, False], ids=("defender", "no-defender"))
def test_a_target_create_refuses_a_season_the_preview_refuses(
    client, authenticate, served, season, with_defender
):
    body = {"opponent": "OKC", "qualifiers": [CORNER_THREE], "season": season}
    if with_defender:
        body["conditions"] = _defender(bt.EMBIID)

    refused = client.post("/api/user/targets", json=body, headers=authenticate())

    assert refused.status_code == 400
    assert refused.get_json()["error"]["code"] == "invalid_input"
    assert client.get("/api/user/targets", headers=authenticate()).get_json()["targets"] == []


# --- last season's Diet where this season's is thin (crf04/statsplus#417) ---


def _publish_thin_new_season(world, *, thin=DIET_STREAM_KEYS):
    """Activate 2026-27 with each Diet stream in ``thin`` under the five-game floor.

    LeBron's 2026-27 is five games, one against OKC, and his Corner 3 share
    is 0.1, which fails ``CORNER_THREE``; last season's 0.42 fits it.
    """

    world.compose("player_game_logs", NEW, {"rows": _season_logs(NEW, okc_games=1)})
    for base, (stream, *_rest) in DIET_STREAMS.items():
        games = OPENING_WEEK_GAMES if stream in thin else 10
        world.compose(stream, NEW, _diet_rows(base, NEW, 0.1, games=games))


def _shares(body):
    return [
        (share["base"], share["share"], share["league_average_share"], share["diet_season"])
        for share in body["players"][0]["shares"]
    ]


def test_a_thin_2026_27_diet_fits_on_last_seasons_share_labelled_2025_26(world):
    target = world.saved_target()
    _publish_thin_new_season(world)

    body, _ = world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert (*_season(body), _fitting(body)) == (NEW, "requested", [bt.LEBRON])
    assert _shares(body) == [("shot_zones", 0.42, 0.36, LAST)]
    lebron = body["players"][0]
    assert (lebron["season_games"], lebron["season_averages"]["PTS"]) == (5, 12.0)
    assert [game["stats"]["PTS"] for game in lebron["games"]] == [12.0]
    assert body["games_considered"] == {"played": 1, "kept": 1}


def test_a_2026_27_share_that_is_not_thin_and_fails_never_falls_back(world):
    target = world.saved_target()
    _publish_thin_new_season(world, thin=())

    body, _ = world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert _fitting(body) == []


def test_a_player_thin_in_both_seasons_is_left_out(world):
    for base, (stream, *_rest) in DIET_STREAMS.items():
        world.compose(stream, LAST, _diet_rows(base, LAST, 0.42, games=OPENING_WEEK_GAMES))
    target = world.saved_target()
    _publish_thin_new_season(world)

    body, _ = world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert _fitting(body) == []


def test_each_diet_base_falls_back_on_its_own(world, monkeypatch):
    # 2026-27 Transition 0.6 against Tatum's 0.3: a 0.45 baseline.
    monkeypatch.setitem(OTHER_BASE_SHARE, NEW, 0.6)
    target = world.users.create_target(OWNER, opponent="OKC", qualifiers=[CORNER_THREE, bt.TRANSITION])
    _publish_thin_new_season(world, thin={"exact_shot_zones"})

    body, _ = world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert _fitting(body) == [bt.LEBRON]
    assert _shares(body) == [("shot_zones", 0.42, 0.36, LAST), ("play_types", 0.6, 0.45, NEW)]


def test_a_2025_26_backtest_has_no_fallback_and_labels_every_share_2025_26(world):
    target = world.users.create_target(OWNER, opponent="OKC", qualifiers=[CORNER_THREE, SCORES_TEN])
    _publish_thin_new_season(world)

    body, _ = world.backtests().backtest(OWNER, target["id"], season=LAST)

    assert _shares(body) == [("shot_zones", 0.42, 0.36, LAST), ("season_average", None, None, None)]


def test_a_2025_26_diet_revocation_is_never_served_from_a_2026_27_entry(world):
    # Two 2025-26 shot-zone rows: 0.45 (baseline (0.45 + 0.30) / 2) over 0.42.
    world.compose("exact_shot_zones", LAST, _diet_rows("shot_zones", LAST, 0.45))
    target = world.saved_target()
    _publish_thin_new_season(world)
    service = world.backtests(redis_client=bt.FakeRedis())

    first, first_state = service.backtest(OWNER, target["id"], season=NEW)
    again, again_state = service.backtest(OWNER, target["id"], season=NEW)
    world.revoke("exact_shot_zones", LAST)
    revoked, revoked_state = service.backtest(OWNER, target["id"], season=NEW)
    batch, _ = service.backtest_all(OWNER, season=NEW)

    assert (first_state, again_state, revoked_state) == ("miss", "hit", "miss")
    assert again == first
    assert _shares(first) == [("shot_zones", 0.45, 0.375, LAST)]
    assert _shares(revoked) == [("shot_zones", 0.42, 0.36, LAST)]
    assert batch["backtests"] == [{"target_id": target["id"], "status": "ok", "backtest": revoked}]


def test_a_2026_27_preview_fits_a_thin_diet_on_last_seasons_share(world):
    _publish_thin_new_season(world)
    draft = world.users.validate_target_draft(opponent="OKC", qualifiers=[CORNER_THREE], season=NEW)

    body = TargetPreviewService(
        backtests=world.backtests(),
        resolutions=IdleTonight(),
        matchups=object(),
        injuries=None,
        settings=world.settings,
        publication_reader=world.reader,
    ).preview(draft, season=NEW)

    assert _fitting(body) == [bt.LEBRON]
    assert _shares(body) == [("shot_zones", 0.42, 0.36, LAST)]


@pytest.mark.parametrize(
    ("last_games", "fitting"), [(10, [(bt.LEBRON, LAST)]), (OPENING_WEEK_GAMES, [])], ids=("fits", "thin")
)
def test_a_held_2026_27_backtest_judges_its_fallback_at_2025_26s_own_floor(world, last_games, fitting):
    # The held season clears one game; 2025-26 still needs five.
    for base, (stream, *_rest) in DIET_STREAMS.items():
        world.compose(stream, LAST, _diet_rows(base, LAST, 0.42, games=last_games))
    _hold_new_season(world)
    # LeBron has no 2026-27 shot-zone share at all.
    zones = _diet_rows("shot_zones", NEW, 0.5)
    zones["rows"] = [row for row in zones["rows"] if row["player_id"] != bt.LEBRON]
    world.compose("exact_shot_zones", NEW, zones, hold=True)
    target = world.saved_target()

    body, _ = world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert body["published_season"] == LAST
    assert [
        (player["canonical_id"], player["shares"][0]["diet_season"]) for player in body["players"]
    ] == fitting


@pytest.mark.parametrize(
    ("points", "shares"),
    [(10, [("shot_zones", 0.42, 0.36, LAST), ("season_average", None, None, None)]), (20, None)],
    ids=("2026-27-average-fits", "only-2025-26-average-fits"),
)
def test_an_average_qualifier_beside_a_fallback_share_reads_2026_27(world, points, shares):
    # LeBron averages 12 points in 2026-27 and 30 in 2025-26.
    scores = {**SCORES_TEN, "threshold": points}
    target = world.users.create_target(OWNER, opponent="OKC", qualifiers=[CORNER_THREE, scores])
    _publish_thin_new_season(world)

    body, _ = world.backtests().backtest(OWNER, target["id"], season=NEW)

    assert (_shares(body) if body["players"] else None) == shares


def test_a_held_2026_27_entry_is_never_served_after_2025_26s_floor_changes(world):
    for base, (stream, *_rest) in DIET_STREAMS.items():
        world.compose(stream, LAST, _diet_rows(base, LAST, 0.42, games=5))
    _hold_new_season(world)
    zones = _diet_rows("shot_zones", NEW, 0.5)
    zones["rows"] = [row for row in zones["rows"] if row["player_id"] != bt.LEBRON]
    world.compose("exact_shot_zones", NEW, zones, hold=True)
    target = world.saved_target()
    redis = bt.FakeRedis()

    five, five_state = world.backtests(redis_client=redis).backtest(OWNER, target["id"], season=NEW)
    # The held season is judged at one game either way; only 2025-26's floor moves.
    world.settings = world.settings.model_copy(update={"matchup_scores": MatchupScoreSettings(min_games=6)})
    six, six_state = world.backtests(redis_client=redis).backtest(OWNER, target["id"], season=NEW)

    assert (five_state, _fitting(five)) == ("miss", [bt.LEBRON])
    assert (six_state, _fitting(six)) == ("miss", [])
