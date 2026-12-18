"""Average Qualifiers on play-by-play season averages (crf04/statsplus#563).

A Target is saved through ``UserService`` and backtested over a real composed
``player_game_logs`` Publication, and the game-logs route reads the same
Publication, so the two season averages are compared on one stored season.
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine

from app.errors import InvalidInputError
from app.models.athlete_catalog import AthleteCatalog
from app.services.athlete_catalog_service import AthleteCatalogReader
from app.services.game_logs_source import StoredGameLogsSource
from app.services.game_service import GameService
from tests import test_target_backtest as bt
from tests.services import test_backtest_seasons as seasons

LAST = seasons.LAST
#: LeBron's five games, oldest first; the first two are against OKC.
PBP_BY_GAME = {
    "field_goals_made": [10, 30, 12, 8, 0],
    "pbp_shot_quality": [0.5, 0.6, 0.55, 0.45, 0.4],
    "pbp_unassisted_fgm": [10, 0, 6, 4, 0],
    "pbp_and_one_trips": [1, 3, 0, 2, 0],
    "pbp_avg_2pt_distance": [5.0, 6.0, 7.0, 8.0, 9.0],
    "pbp_avg_3pt_distance": [25.0, 25.5, 26.0, 26.5, 27.0],
    "pbp_shooting_fouls_drawn": [4, 6, 5, 7, 3],
    "pbp_2pt_fouls_drawn": [3, 5, 4, 6, 2],
    "pbp_3pt_fouls_drawn": [1, 1, 1, 1, 1],
    "pbp_ast_points": [10, 12, 14, 16, 18],
    "pbp_putback_pts": [2, 0, 4, 0, 2],
    "pbp_second_chance_pts": [4, 2, 6, 0, 3],
    "pbp_penalty_pts": [2, 2, 2, 2, 3],
    "pbp_self_oreb": [1, 0, 2, 0, 1],
    "pbp_live_tov": [2, 1, 3, 1, 3],
    "pbp_dead_tov": [1, 1, 0, 0, 1],
    "pbp_bad_pass_tov": [1, 0, 2, 1, 1],
    "pbp_lost_ball_tov": [0, 1, 1, 0, 0],
    "pbp_bad_pass_stl": [1, 1, 0, 2, 1],
    "pbp_lost_ball_stl": [0, 0, 1, 1, 0],
    "pbp_recovered_blk": [1, 0, 0, 0, 0],
}
#: Each code's season average over those games, and the game-logs key it reads.
#: UAST_FG% and AND1% are ratios of sums over the games with a make: 20 / 60
#: and 6 / 60, never the mean of per-game ratios (50%).
EXPECTED = {
    "xEFG%": (50.0, "PBP_SHOT_QUALITY"),
    "UAST_FG%": (33.3333, "PBP_SELF_FG_PCT"),
    "AND1%": (10.0, "PBP_AND_ONE_PCT"),
    "2PT_DIST": (7.0, "PBP_AVG_2PT_DISTANCE"),
    "3PT_DIST": (26.0, "PBP_AVG_3PT_DISTANCE"),
    "SFD": (5.0, "PBP_SHOOTING_FOULS_DRAWN"),
    "2PT_SFD": (4.0, "PBP_2PT_FOULS_DRAWN"),
    "3PT_SFD": (1.0, "PBP_3PT_FOULS_DRAWN"),
    "AST_PTS": (14.0, "PBP_AST_POINTS"),
    "PUTBACK_PTS": (1.6, "PBP_PUTBACK_PTS"),
    "2ND_CH_PTS": (3.0, "PBP_SECOND_CHANCE_PTS"),
    "PEN_PTS": (2.2, "PBP_PENALTY_PTS"),
    "SELF_OREB": (0.8, "PBP_SELF_OREB"),
    "LIVE_TOV": (2.0, "PBP_LIVE_TOV"),
    "DEAD_TOV": (0.6, "PBP_DEAD_TOV"),
    "BP_TOV": (1.0, "PBP_BAD_PASS_TOV"),
    "LB_TOV": (0.4, "PBP_LOST_BALL_TOV"),
    "BP_STL": (1.0, "PBP_BAD_PASS_STL"),
    "LB_STL": (0.4, "PBP_LOST_BALL_STL"),
    "REC_BLK": (0.2, "PBP_RECOVERED_BLK"),
}
PERCENT = {"xEFG%", "UAST_FG%", "AND1%"}


def _world(tmp_path, *, drop_pbp_games=()):
    """LeBron's season with play-by-play, less the games at ``drop_pbp_games``."""

    built = seasons.World(create_engine(f"sqlite:///{tmp_path / 'pbp.sqlite3'}"))
    rows = seasons._season_logs(LAST, okc_games=2)
    lebron = [row for row in rows if row["player_id"] == bt.LEBRON]
    for index, row in enumerate(lebron):
        for field, values in PBP_BY_GAME.items():
            if field == "field_goals_made" or index not in drop_pbp_games:
                row[field] = values[index]
    built.compose("player_game_logs", LAST, {"rows": rows})
    for stream, *_rest in seasons.DIET_STREAMS.values():
        built.publish_diet(stream, LAST, corner_three=0.42)
    return built


@pytest.fixture
def world(tmp_path):
    built = _world(tmp_path)
    yield built
    built.engine.dispose()


def _average(stat, threshold, comparator="at_or_above"):
    return {"base": "season_average", "stat": stat, "comparator": comparator, "threshold": threshold}


def _fits(world, *qualifiers):
    target = world.users.create_target(seasons.OWNER, opponent="OKC", qualifiers=list(qualifiers), note=None)
    body, _ = world.backtests().backtest(seasons.OWNER, target["id"])
    return body


@pytest.mark.parametrize(("stat", "expected"), [(stat, value) for stat, (value, _key) in EXPECTED.items()])
def test_each_play_by_play_code_fits_at_its_season_average_and_not_above(world, stat, expected):
    body = _fits(world, _average(stat, expected - 0.01))

    assert [player["canonical_id"] for player in body["players"]] == [bt.LEBRON]
    # Qualifier-only: the Target's columns are the player-rule defaults.
    assert body["stat_columns"] == ["PTS", "PTS/36"]
    assert _fits(world, _average(stat, expected + 0.01))["players"] == []
    assert [p["canonical_id"] for p in _fits(world, _average(stat, expected, "at_or_below"))["players"]] == [
        bt.LEBRON
    ]


@pytest.fixture
def game_logs(dependencies, world):
    with world.engine.begin() as connection:
        connection.execute(
            AthleteCatalog.__table__.insert(),
            {
                "season": LAST,
                "player_id": bt.LEBRON,
                "display_name": "LeBron James",
                "roster_status": "active",
                "is_active": True,
                "is_active_for_season": True,
                "published_at": seasons.NOW,
            },
        )
    settings = world.settings.model_copy(
        update={"cache": world.settings.cache.model_copy(update={"enabled": False})}
    )
    dependencies.game_service = GameService(
        world.engine,
        Mock(),
        settings=settings,
        game_logs_source=StoredGameLogsSource(world.logs),
        publication_reader=world.reader,
        game_log_seasons=world.logs,
        athlete_catalog=AthleteCatalogReader(world.engine),
    )


def test_the_target_average_is_the_game_logs_season_average_on_the_targets_scale(game_logs, client, world):
    response = client.get(f"/api/games/game_logs?player_name=LeBron+James&season_filter={LAST}")
    assert response.status_code == 200, response.get_json()
    season = response.get_json()["season_averages"][0]

    assert {
        stat: round(season[key] * (100 if stat in PERCENT else 1), 4)
        for stat, (_value, key) in EXPECTED.items()
    } == {stat: value for stat, (value, _key) in EXPECTED.items()}


def test_a_player_with_no_play_by_play_never_fits_even_at_zero(tmp_path):
    built = _world(tmp_path, drop_pbp_games=range(5))
    try:
        assert _fits(built, _average("SFD", 0))["players"] == []
        assert _fits(built, _average("UAST_FG%", 100, "at_or_below"))["players"] == []
        # The box score still qualifies him.
        assert [p["canonical_id"] for p in _fits(built, _average("PTS", 1))["players"]] == [bt.LEBRON]
    finally:
        built.engine.dispose()


def test_games_without_play_by_play_are_skipped_and_too_few_left_is_thin(tmp_path):
    # Four of five games keep play-by-play: under the five-game floor.
    built = _world(tmp_path, drop_pbp_games=(1,))
    try:
        assert _fits(built, _average("SFD", 0))["players"] == []
        assert [p["canonical_id"] for p in _fits(built, _average("PTS", 1))["players"]] == [bt.LEBRON]
    finally:
        built.engine.dispose()


@pytest.mark.parametrize("stat", ["SFD", "UAST_FG%"])
def test_play_by_play_codes_are_refused_as_stat_columns(world, stat):
    with pytest.raises(InvalidInputError, match="Stat columns"):
        world.users.create_target(
            seasons.OWNER,
            opponent="OKC",
            qualifiers=[_average(stat, 1)],
            note=None,
            stat_preferences={"columns": ["PTS", stat], "graded_by": "PTS"},
        )
