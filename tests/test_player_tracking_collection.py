"""Player tracking values: the provider, the collector, its reruns and the refill.

The NBA.com documents are recorded subsets of the real responses for
ORL @ BOS (game 0022501186) and TOR vs BKN (game 0022501192) on 2026-04-12; only
the network boundary is replaced.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from sqlalchemy import create_engine, text

from app.migrations import run_migrations
from app.providers.nba_tracking import NBATrackingProvider
from app.services.player_tracking_collection import PlayerTrackingCollectionService
from app.services.player_tracking_repository import PlayerTrackingRepository
from app.utils.telemetry import ProviderResponseError

FIXTURES = Path("tests/fixtures/nba_tracking")
SEASON = "2025-26"
BOS_GAME, TOR_GAME = "0022501186", "0022501192"
DAY = date(2026, 4, 12)
SCHEIERMAN, GARZA, CARTER, PRITCHARD, BANCHERO = 1631248, 1630568, 1628975, 1630202, 1631094
WALTER, BATTLE, BARNES, SMITH, CLAXTON = 1642266, 1642419, 1630567, 1641869, 1629651


def _document(name):
    return json.loads((FIXTURES / name).read_text())


def _box(game_id):
    return _document(f"boxscoreplayertrackv3_{game_id}.json")


PASSING = _document("leaguedashptstats_passing_2026-04-12.json")


class FakeEndpoint:
    """Stands in for an ``nba_api`` endpoint class and records how it was called."""

    def __init__(self, documents, calls, key):
        self.documents, self.calls, self.key = documents, calls, key

    def __call__(self, **kwargs):
        self.calls.append((self.key, kwargs))
        outcome = self.documents.pop(0) if len(self.documents) > 1 else self.documents[0]
        if isinstance(outcome, Exception):
            raise outcome
        return type("Response", (), {"get_dict": staticmethod(lambda: copy.deepcopy(outcome))})()


@pytest.fixture
def nba_api(monkeypatch):
    """Patch both endpoint classes; ``boxes[game_id]`` and ``passing`` list the replies in order."""

    from nba_api.stats import endpoints

    Tracking = SimpleNamespace(
        boxes={BOS_GAME: [_box(BOS_GAME)], TOR_GAME: [_box(TOR_GAME)]},
        passing=[PASSING],
        calls=[],
    )

    from nba_api.stats.library.http import NBAStatsHTTP

    def box(_http, endpoint, parameters, headers=None, timeout=None, **_kwargs):
        # The box score is fetched as a raw response; replacing the transport
        # (not the endpoint class) keeps nba_api's own parsing in the path.
        assert endpoint == "boxscoreplayertrackv3"
        game_id = parameters["GameID"]
        return FakeEndpoint(Tracking.boxes[game_id], Tracking.calls, "box")(
            game_id=game_id, headers=headers, timeout=timeout
        )

    def day(**kwargs):
        return FakeEndpoint(Tracking.passing, Tracking.calls, "day")(**kwargs)

    monkeypatch.setattr(NBAStatsHTTP, "send_api_request", box)
    monkeypatch.setattr(endpoints, "LeagueDashPtStats", day)
    return Tracking


def _provider():
    return NBATrackingProvider(backoff_seconds=0, sleep=lambda _seconds: None)


def _event(game_id, scheduled="2026-04-12T23:00:00Z", **extra):
    return {
        "nba_game_id": game_id,
        "classification": "Regular Season",
        "status_code": 3,
        "status_text": "Final",
        "scheduled_at": scheduled,
        "postponed_status": None,
        "postponement_evidence": None,
        **extra,
    }


def _service(tmp_path, events, nba_api):
    engine = create_engine(f"sqlite:///{tmp_path / 'tracking.sqlite3'}")
    run_migrations(engine)
    repository = PlayerTrackingRepository(engine)
    ticks = iter(range(10_000))
    service = PlayerTrackingCollectionService(
        _provider(),
        repository,
        lambda season: events,
        clock=lambda: datetime(2026, 4, 13, 10, tzinfo=UTC) + timedelta(minutes=next(ticks)),
        sleep=lambda _seconds: None,
    )
    return service, repository, engine


def _rows(engine):
    with engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT game_id, player_id, reb_chances, oreb_chances, dreb_chances, potential_ast, "
                    "game_date, fetched_at FROM player_game_tracking ORDER BY game_id, player_id"
                )
            )
        ]


def test_the_provider_reads_the_recorded_box_score_and_day_feed(nba_api):
    box = _provider().fetch_game_player_track(TOR_GAME)
    day = _provider().fetch_day_passing(SEASON, DAY)

    assert box[WALTER] == {
        "minutes": 1447,
        "reb_chances": 2,
        "oreb_chances": 0,
        "dreb_chances": 2,
        "touches": 22,
        "secondary_ast": 0,
        "ft_ast": 0,
        "contested_fgm": 1,
        "contested_fga": 2,
        "uncontested_fgm": 2,
        "uncontested_fga": 3,
        "rim_dfgm": 4,
        "rim_dfga": 5,
        "dist_miles": 1.8,
        "avg_speed": 4.5,
    }
    assert box[BATTLE]["reb_chances"] == 0 and box[BATTLE]["minutes"] == 318
    assert box[CLAXTON]["minutes"] == 0 and box[CLAXTON]["touches"] == 0
    assert day[WALTER] == {"potential_ast": 2, "passes_made": 17, "passes_received": 18, "ast_pts_created": 3}
    assert day[BATTLE]["potential_ast"] == 0
    assert CLAXTON not in day


def test_requests_send_the_standard_nba_api_headers_and_the_game_day(nba_api):
    from nba_api.stats.library.http import STATS_HEADERS

    _provider().fetch_game_player_track(TOR_GAME)
    _provider().fetch_day_passing(SEASON, DAY)

    (_, box_call), (_, day_call) = nba_api.calls
    assert box_call["headers"] == STATS_HEADERS and day_call["headers"] == STATS_HEADERS
    assert day_call["season"] == SEASON
    assert day_call["pt_measure_type"] == "Passing"
    assert day_call["per_mode_simple"] == "Totals"
    assert day_call["season_type_all_star"] == "Regular Season"
    assert (day_call["date_from_nullable"], day_call["date_to_nullable"]) == ("04/12/2026", "04/12/2026")


def test_an_empty_body_and_a_timeout_are_retried_then_succeed(nba_api):
    nba_api.boxes[TOR_GAME] = [
        json.JSONDecodeError("Expecting value", "", 0),
        requests.Timeout("slow"),
        _box(TOR_GAME),
    ]

    box = _provider().fetch_game_player_track(TOR_GAME)

    assert box[WALTER]["reb_chances"] == 2
    assert len([call for call in nba_api.calls if call[0] == "box"]) == 3


def test_a_feed_that_keeps_failing_raises_after_the_last_attempt(nba_api):
    nba_api.boxes[TOR_GAME] = [json.JSONDecodeError("Expecting value", "", 0)]

    with pytest.raises(ProviderResponseError):
        _provider().fetch_game_player_track(TOR_GAME)

    assert len(nba_api.calls) == 4


def test_collecting_stores_the_recorded_values_and_zero_rebound_players_keep_their_chances(tmp_path, nba_api):
    service, _repository, engine = _service(tmp_path, [_event(BOS_GAME), _event(TOR_GAME)], nba_api)

    result = service.collect(SEASON)

    assert (result["stored"], result["not_published"], result["failed"], result["remaining"]) == (
        2,
        [],
        [],
        0,
    )
    by_player = {(row[0], row[1]): row[2:6] for row in _rows(engine)}
    # (reb_chances, oreb_chances, dreb_chances, potential_ast)
    assert by_player[(TOR_GAME, WALTER)] == (2, 0, 2, 2)
    assert by_player[(BOS_GAME, SCHEIERMAN)] == (12, 0, 12, 15)
    assert by_player[(BOS_GAME, GARZA)] == (27, 13, 14, 4)
    # A real zero potential assist is stored as 0, and a player the day feed lacks as NULL.
    assert by_player[(BOS_GAME, CARTER)][3] == 0
    assert by_player[(TOR_GAME, BATTLE)][3] == 0
    assert by_player[(BOS_GAME, PRITCHARD)] == (0, 0, 0, None)
    assert by_player[(TOR_GAME, CLAXTON)] == (0, 0, 0, None)
    assert {row[6] for row in _rows(engine)} == {"2026-04-12"}


def test_the_day_feed_is_fetched_once_per_game_day(tmp_path, nba_api):
    service, _repository, _engine = _service(tmp_path, [_event(BOS_GAME), _event(TOR_GAME)], nba_api)

    service.collect(SEASON)

    assert [key for key, _kwargs in nba_api.calls].count("day") == 1


def test_running_twice_changes_nothing(tmp_path, nba_api):
    service, _repository, engine = _service(tmp_path, [_event(BOS_GAME), _event(TOR_GAME)], nba_api)
    service.collect(SEASON)
    first = _rows(engine)
    calls_after_first = len(nba_api.calls)

    second = service.collect(SEASON)

    assert _rows(engine) == first
    assert (second["candidates"], second["stored"]) == (0, 0)
    assert len(nba_api.calls) == calls_after_first


def test_rereading_a_named_game_leaves_identical_rows_including_fetched_at(tmp_path, nba_api):
    service, _repository, engine = _service(tmp_path, [_event(BOS_GAME)], nba_api)
    service.collect(SEASON)
    first = _rows(engine)

    again = service.collect(SEASON, game_ids=[BOS_GAME])

    assert (again["stored"], again["unchanged"]) == (0, 1)
    assert _rows(engine) == first


def test_a_game_with_no_tracking_yet_is_collected_on_the_next_run(tmp_path, nba_api):
    unpublished = copy.deepcopy(_box(TOR_GAME))
    for side in ("homeTeam", "awayTeam"):
        for player in unpublished["boxScorePlayerTrack"][side]["players"]:
            player["statistics"].update(minutes="", reboundChancesTotal=0)
    nba_api.boxes[TOR_GAME] = [unpublished, _box(TOR_GAME)]
    service, _repository, engine = _service(tmp_path, [_event(TOR_GAME)], nba_api)

    first = service.collect(SEASON)

    assert first["not_published"] == [TOR_GAME] and first["stored"] == 0
    assert _rows(engine) == []

    second = service.collect(SEASON)

    assert second["stored"] == 1
    assert {(row[1], row[2]) for row in _rows(engine)} >= {(WALTER, 2)}


UNPUBLISHED_GAME = "0022600119"


def test_a_box_score_nba_com_has_not_published_is_retried_not_a_crash(tmp_path, nba_api):
    # Recorded 2026-10-27 11:00 UTC, the morning after the game: no players and
    # null team statistics. nba_api's BoxScorePlayerTrackV3 class raised
    # AttributeError on it and killed the first production cron run.
    nba_api.boxes[UNPUBLISHED_GAME] = [
        _document(f"boxscoreplayertrackv3_{UNPUBLISHED_GAME}_unpublished.json")
    ]

    assert _provider().fetch_game_player_track(UNPUBLISHED_GAME) == {}

    service, _repository, engine = _service(tmp_path, [_event(UNPUBLISHED_GAME), _event(TOR_GAME)], nba_api)
    result = service.collect(SEASON)

    assert result["not_published"] == [UNPUBLISHED_GAME]
    assert result["failed"] == []
    assert result["stored_game_ids"] == [TOR_GAME]
    assert {row[0] for row in _rows(engine)} == {TOR_GAME}


def test_a_game_the_day_feed_does_not_list_yet_waits_for_a_later_run(tmp_path, nba_api):
    empty = copy.deepcopy(PASSING)
    empty["resultSets"][0]["rowSet"] = []
    nba_api.passing[:] = [empty, PASSING]
    service, _repository, engine = _service(tmp_path, [_event(TOR_GAME)], nba_api)

    assert service.collect(SEASON)["not_published"] == [TOR_GAME]
    assert _rows(engine) == []

    assert service.collect(SEASON)["stored"] == 1
    assert {row[5] for row in _rows(engine) if row[1] == WALTER} == {2}


def test_a_failed_fetch_is_reported_and_does_not_block_the_next_game(tmp_path, nba_api):
    nba_api.boxes[BOS_GAME] = [requests.ConnectionError("no route")]
    service, _repository, engine = _service(tmp_path, [_event(BOS_GAME), _event(TOR_GAME)], nba_api)

    result = service.collect(SEASON)

    assert [item["game_id"] for item in result["failed"]] == [BOS_GAME]
    assert result["stored_game_ids"] == [TOR_GAME]
    assert {row[0] for row in _rows(engine)} == {TOR_GAME}


def test_only_completed_regular_season_games_are_candidates_and_max_games_bounds_a_run(tmp_path, nba_api):
    events = [
        _event(BOS_GAME),
        _event(TOR_GAME),
        _event("0042500101", classification="Playoffs"),
        _event("0022501999", status_code=1, status_text="7:00 PM ET"),
    ]
    service, _repository, _engine = _service(tmp_path, events, nba_api)

    result = service.collect(SEASON, max_games=1)

    assert (result["candidates"], result["attempted"], result["remaining"]) == (2, 1, 1)
    with pytest.raises(ValueError, match="0042500101"):
        service.collect(SEASON, game_ids=["0042500101"])


def test_the_game_date_is_the_eastern_date_of_the_tip(tmp_path, nba_api):
    # 00:30 UTC on the 13th is 8:30 PM Eastern on the 12th.
    service, _repository, engine = _service(
        tmp_path, [_event(TOR_GAME, scheduled="2026-04-13T00:30:00Z")], nba_api
    )

    service.collect(SEASON)

    assert {row[6] for row in _rows(engine)} == {"2026-04-12"}
    day_call = next(kwargs for key, kwargs in nba_api.calls if key == "day")
    assert day_call["date_from_nullable"] == "04/12/2026"


def test_the_refresh_script_runs_the_collector_for_each_season_and_exits_1_on_a_failure(
    tmp_path, monkeypatch
):
    from scripts import tracking_refresh

    seen = []

    class Service:
        def collect(self, season, **kwargs):
            seen.append((season, kwargs))
            return {"season": season, "failed": [{"game_id": "x"}] if season == "2026-27" else []}

    dependencies = type(
        "Dependencies",
        (),
        {"player_tracking_collection_service": Service(), "engine": create_engine("sqlite://")},
    )()
    monkeypatch.setattr("app.dependencies.build_dependencies", lambda settings: dependencies)
    monkeypatch.setattr("app.migrations.run_migrations", lambda engine: None)

    code = tracking_refresh.main(
        [
            "--season", "2025-26", "--season", "2026-27",
            "--database-url", f"sqlite:///{tmp_path / 'x.sqlite3'}",
            "--max-games", "5", "--throttle", "0",
        ]
    )  # fmt: skip

    assert code == 1
    assert seen == [
        ("2025-26", {"max_games": 5, "throttle_seconds": 0.0, "game_ids": None, "refill": False}),
        ("2026-27", {"max_games": 5, "throttle_seconds": 0.0, "game_ids": None, "refill": False}),
    ]


class UnavailableFeeds:
    """Serves the recorded Walter game for ``TOR_GAME``; any other game fails as ``outcome`` says."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.requested = []

    def fetch_game_player_track(self, game_id):
        self.requested.append(game_id)
        if game_id == TOR_GAME:
            return _provider_box(TOR_GAME)
        if self.outcome == "failed_fetch":
            raise ProviderResponseError("boxscoreplayertrackv3 is down")
        minutes = 0 if self.outcome == "unpublished_box" else 1800
        line = {**_provider_box(TOR_GAME)[WALTER], "minutes": minutes}
        if self.outcome == "all_null":
            # Published, but holding none of the fields added in statsplus#564.
            line.update({column: None for column in NEW_COLUMNS if column in line})
        return {WALTER: line}

    def fetch_day_passing(self, season, day):
        # The empty Passing feed: nothing is listed for the unavailable games' days.
        return {WALTER: {"potential_ast": 2}} if day == DAY else {}


def _provider_box(game_id):
    from app.providers.nba_tracking import parse_box_score_player_track

    return parse_box_score_player_track(_box(game_id))


@pytest.mark.parametrize("outcome", ["unpublished_box", "failed_fetch", "empty_passing_feed"])
def test_games_that_never_publish_cannot_starve_a_newer_available_game(tmp_path, outcome):
    engine = create_engine(f"sqlite:///{tmp_path / 'starve.sqlite3'}")
    run_migrations(engine)
    repository = PlayerTrackingRepository(engine)
    # Three unpublished games older than the one that has published.
    events = [_event(f"002250100{n}", scheduled=f"2026-04-0{n}T23:00:00Z") for n in (1, 2, 3)]
    events.append(_event(TOR_GAME))
    feeds = UnavailableFeeds(outcome)
    ticks = iter(range(10_000))
    service = PlayerTrackingCollectionService(
        feeds,
        repository,
        lambda season: events,
        clock=lambda: datetime(2026, 4, 13, 10, tzinfo=UTC) + timedelta(minutes=next(ticks)),
    )

    first = service.collect(SEASON, max_games=3)
    second = service.collect(SEASON, max_games=3)

    assert first["stored"] == 0 and first["remaining"] == 1
    assert feeds.requested[:3] == ["0022501001", "0022501002", "0022501003"]
    # The second run tries the never-tried game before retrying any of the three.
    assert feeds.requested[3] == TOR_GAME
    assert second["stored_game_ids"] == [TOR_GAME]
    # The unavailable games stay retryable, least recently tried first.
    third = service.collect(SEASON, max_games=2)
    # 003 was tried before the second run retried 001 and 002.
    assert feeds.requested[-2:] == ["0022501003", "0022501001"]
    assert third["remaining"] == 1


def test_a_stored_game_loses_its_attempt_record(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'attempts.sqlite3'}")
    run_migrations(engine)
    repository = PlayerTrackingRepository(engine)
    repository.record_attempt(SEASON, TOR_GAME, "not_published", datetime(2026, 4, 13, tzinfo=UTC))

    repository.replace_game(
        SEASON,
        TOR_GAME,
        DAY,
        [{"player_id": WALTER, "reb_chances": 2, "oreb_chances": 0, "dreb_chances": 2, "potential_ast": 2}],
        datetime(2026, 4, 14, tzinfo=UTC),
    )

    assert repository.attempts(SEASON) == {}


def test_reads_are_scoped_to_the_season(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'seasons.sqlite3'}")
    run_migrations(engine)
    repository = PlayerTrackingRepository(engine)
    counts = {"reb_chances": 2, "oreb_chances": 0, "dreb_chances": 2, "potential_ast": 2}
    repository.replace_game(
        SEASON, TOR_GAME, DAY, [{"player_id": WALTER, **counts}], datetime(2026, 4, 14, tzinfo=UTC)
    )
    repository.replace_game(
        "2026-27",
        "0022600001",
        date(2026, 10, 23),
        [{"player_id": WALTER, **counts, "reb_chances": 9}],
        datetime(2026, 10, 24, tzinfo=UTC),
    )

    unset = dict.fromkeys(NEW_COLUMNS)
    assert repository.for_player(SEASON, WALTER) == {TOR_GAME: {**counts, **unset}}
    assert repository.for_player("2026-27", WALTER) == {"0022600001": {**counts, **unset, "reb_chances": 9}}
    assert repository.stored_game_ids("2026-27") == {"0022600001"}


NEW_COLUMNS = (
    "touches",
    "passes_made",
    "passes_received",
    "secondary_ast",
    "ft_ast",
    "ast_pts_created",
    "contested_fgm",
    "contested_fga",
    "uncontested_fgm",
    "uncontested_fga",
    "rim_dfgm",
    "rim_dfga",
    "dist_miles",
    "avg_speed",
)


def _new_values(engine):
    """``{(game_id, player_id): (*NEW_COLUMNS)}`` as stored."""

    with engine.connect() as connection:
        return {
            (row[0], row[1]): tuple(row[2:])
            for row in connection.execute(
                text(f"SELECT game_id, player_id, {', '.join(NEW_COLUMNS)} FROM player_game_tracking")
            )
        }


def test_collecting_stores_every_field_both_feeds_return(tmp_path, nba_api):
    service, _repository, engine = _service(tmp_path, [_event(BOS_GAME), _event(TOR_GAME)], nba_api)

    service.collect(SEASON)

    stored = _new_values(engine)
    # Scottie Barnes, TOR vs BKN: box track and the day's Passing row.
    assert stored[(TOR_GAME, BARNES)] == (72, 68, 69, 3, 3, 31, 4, 6, 4, 5, 1, 4, 2.26, 4.25)
    assert stored[(TOR_GAME, WALTER)] == (22, 17, 18, 0, 0, 3, 1, 2, 2, 3, 4, 5, 1.8, 4.5)
    # Pritchard is in the box score but not the day feed: its passing fields stay NULL.
    assert stored[(BOS_GAME, PRITCHARD)] == (0, None, None, 0, 0, None, 0, 0, 0, 0, 0, 0, 0.0, 0.0)


def test_a_field_the_feeds_do_not_return_is_stored_as_null_not_zero(tmp_path, nba_api):
    box = _box(TOR_GAME)
    for side in ("homeTeam", "awayTeam"):
        for player in box["boxScorePlayerTrack"][side]["players"]:
            del player["statistics"]["touches"], player["statistics"]["distance"]
    passing = copy.deepcopy(PASSING)
    result_set = passing["resultSets"][0]
    dropped = result_set["headers"].index("PASSES_MADE")
    del result_set["headers"][dropped]
    for row in result_set["rowSet"]:
        del row[dropped]
    nba_api.boxes[TOR_GAME] = [box]
    nba_api.passing[:] = [passing]
    service, _repository, engine = _service(tmp_path, [_event(TOR_GAME)], nba_api)

    service.collect(SEASON)

    assert _new_values(engine)[(TOR_GAME, WALTER)] == (
        None, None, 18, 0, 0, 3, 1, 2, 2, 3, 4, 5, None, 4.5
    )  # fmt: skip


def _store_legacy_game(repository, game_id, player_counts):
    """A game collected before the new fields existed: four counts, every new field NULL."""

    repository.replace_game(
        SEASON,
        game_id,
        DAY,
        [
            {
                "player_id": player_id,
                "reb_chances": reb,
                "oreb_chances": 0,
                "dreb_chances": reb,
                "potential_ast": pot,
            }
            for player_id, reb, pot in player_counts
        ],
        datetime(2026, 4, 13, tzinfo=UTC),
    )


def test_a_refill_rereads_stored_games_missing_the_new_fields_and_a_second_run_does_nothing(
    tmp_path, nba_api
):
    service, repository, engine = _service(tmp_path, [_event(BOS_GAME), _event(TOR_GAME)], nba_api)
    _store_legacy_game(repository, BOS_GAME, [(SCHEIERMAN, 12, 15)])
    _store_legacy_game(repository, TOR_GAME, [(WALTER, 2, 2)])

    first = service.collect(SEASON, refill=True)

    assert (first["candidates"], first["stored_game_ids"], first["remaining"]) == (2, [BOS_GAME, TOR_GAME], 0)
    assert _new_values(engine)[(TOR_GAME, WALTER)] == (22, 17, 18, 0, 0, 3, 1, 2, 2, 3, 4, 5, 1.8, 4.5)
    # Both games share a date: one day-feed request serves the whole refill.
    assert [key for key, _kwargs in nba_api.calls] == ["box", "day", "box"]
    rows = _rows(engine)
    calls = len(nba_api.calls)

    second = service.collect(SEASON, refill=True)

    assert (second["candidates"], second["attempted"], second["stored"]) == (0, 0, 0)
    assert len(nba_api.calls) == calls
    assert _rows(engine) == rows


def test_a_refill_skips_games_already_holding_new_fields_and_honours_max_games(tmp_path, nba_api):
    events = [_event(BOS_GAME), _event(TOR_GAME), _event("0022501193")]
    service, repository, _engine = _service(tmp_path, events, nba_api)
    service.collect(SEASON, game_ids=[BOS_GAME])
    _store_legacy_game(repository, TOR_GAME, [(WALTER, 2, 2)])
    _store_legacy_game(repository, "0022501193", [(WALTER, 1, 1)])
    nba_api.calls.clear()

    result = service.collect(SEASON, refill=True, max_games=1)

    assert (result["candidates"], result["attempted"], result["remaining"]) == (2, 1, 1)
    assert [kwargs["game_id"] for key, kwargs in nba_api.calls if key == "box"] == [TOR_GAME]


def test_the_refresh_script_refill_flag_reaches_the_collector_and_excludes_game_ids(tmp_path, monkeypatch):
    from scripts import tracking_refresh

    seen = []

    class Service:
        def collect(self, season, **kwargs):
            seen.append(kwargs)
            return {"season": season, "failed": []}

    dependencies = type(
        "Dependencies",
        (),
        {"player_tracking_collection_service": Service(), "engine": create_engine("sqlite://")},
    )()
    monkeypatch.setattr("app.dependencies.build_dependencies", lambda settings: dependencies)
    monkeypatch.setattr("app.migrations.run_migrations", lambda engine: None)
    database = f"sqlite:///{tmp_path / 'x.sqlite3'}"

    assert (
        tracking_refresh.main(
            ["--season", SEASON, "--database-url", database, "--refill", "--max-games", "50"]
        )
        == 0
    )
    assert seen == [{"max_games": 50, "throttle_seconds": 0.6, "game_ids": None, "refill": True}]
    with pytest.raises(SystemExit):
        tracking_refresh.main(
            ["--season", SEASON, "--database-url", database, "--refill", "--game-id", BOS_GAME]
        )


@pytest.mark.parametrize("outcome", ["unpublished_box", "failed_fetch", "empty_passing_feed", "all_null"])
def test_a_bounded_refill_moves_past_an_older_game_the_feeds_never_fill(tmp_path, outcome):
    engine = create_engine(f"sqlite:///{tmp_path / 'refill.sqlite3'}")
    run_migrations(engine)
    repository = PlayerTrackingRepository(engine)
    older = "0022501001"
    # The all-NULL game publishes on the day the day feed lists Walter; the others never do.
    tip = "2026-04-12T20:00:00Z" if outcome == "all_null" else "2026-04-01T23:00:00Z"
    events = [_event(older, scheduled=tip), _event(TOR_GAME)]
    _store_legacy_game(repository, older, [(WALTER, 1, 1)])
    _store_legacy_game(repository, TOR_GAME, [(WALTER, 2, 2)])
    feeds = UnavailableFeeds(outcome)
    ticks = iter(range(10_000))
    service = PlayerTrackingCollectionService(
        feeds,
        repository,
        lambda season: events,
        clock=lambda: datetime(2026, 4, 13, 10, tzinfo=UTC) + timedelta(minutes=next(ticks)),
    )

    service.collect(SEASON, refill=True, max_games=1)
    second = service.collect(SEASON, refill=True, max_games=1)

    assert feeds.requested == [older, TOR_GAME]
    assert second["stored_game_ids"] == [TOR_GAME]
    assert repository.game_ids_missing_fields(SEASON) == {older}
    # The unfilled game stays retryable.
    third = service.collect(SEASON, refill=True, max_games=1)
    assert feeds.requested[-1] == older
    assert third["candidates"] == 1
