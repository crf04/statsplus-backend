"""Postgres checks for the player-tracking store (crf04/statsplus-backend#604):
migration 078, whole-game replace and the batched read."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import create_engine, inspect, text

from app.migrations import run_migrations
from app.services.player_tracking_repository import FIELD_COLUMNS, PlayerTrackingRepository

pytestmark = [pytest.mark.integration, pytest.mark.real_migrations]

SEASON = "2025-26"
FETCHED = datetime(2026, 4, 13, 10, tzinfo=UTC)
LATER = datetime(2026, 4, 14, 10, tzinfo=UTC)


@pytest.fixture
def engine():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set; skipping Postgres integration tests")
    engine = create_engine(url, pool_size=4)
    with engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    run_migrations(engine)
    yield engine
    engine.dispose()


def _rows():
    return [
        {"player_id": 1642266, "reb_chances": 2, "oreb_chances": 0, "dreb_chances": 2, "potential_ast": 2},
        {"player_id": 1629651, "reb_chances": 0, "oreb_chances": 0, "dreb_chances": 0, "potential_ast": None},
    ]


def test_migration_078_creates_the_nullable_table_and_reruns_cleanly(engine):
    columns = {column["name"]: column for column in inspect(engine).get_columns("player_game_tracking")}

    assert {name for name in columns if columns[name]["nullable"]} == {
        "reb_chances",
        "oreb_chances",
        "dreb_chances",
        "potential_ast",
        *FIELD_COLUMNS,
    }
    assert {str(columns[name]["type"]) for name in ("dist_miles", "avg_speed")} == {"DOUBLE PRECISION"}
    assert run_migrations(engine).applied == ()


def test_replacing_a_game_twice_leaves_identical_rows_and_keeps_the_first_fetch_time(engine):
    repository = PlayerTrackingRepository(engine)
    assert repository.replace_game(SEASON, "0022501192", date(2026, 4, 12), _rows(), FETCHED) is True

    def stored():
        with engine.connect() as connection:
            return connection.execute(text("SELECT * FROM player_game_tracking ORDER BY player_id")).all()

    first = stored()

    assert repository.replace_game(SEASON, "0022501192", date(2026, 4, 12), _rows(), LATER) is False
    assert stored() == first
    assert repository.for_player(SEASON, 1642266) == {
        "0022501192": {
            "reb_chances": 2,
            "oreb_chances": 0,
            "dreb_chances": 2,
            "potential_ast": 2,
            **dict.fromkeys(FIELD_COLUMNS),
        }
    }
    assert repository.for_player(SEASON, 1629651)["0022501192"]["potential_ast"] is None
    assert repository.stored_game_ids(SEASON) == {"0022501192"}


def test_a_changed_value_replaces_the_game_whole(engine):
    repository = PlayerTrackingRepository(engine)
    repository.replace_game(SEASON, "0022501192", date(2026, 4, 12), _rows(), FETCHED)
    changed = [{**_rows()[0], "potential_ast": 3}]

    assert repository.replace_game(SEASON, "0022501192", date(2026, 4, 12), changed, LATER) is True

    assert repository.for_players(SEASON, [1642266, 1629651]) == {
        1642266: {
            "0022501192": {
                "reb_chances": 2,
                "oreb_chances": 0,
                "dreb_chances": 2,
                "potential_ast": 3,
                **dict.fromkeys(FIELD_COLUMNS),
            }
        }
    }


def test_migration_092_adds_the_fields_to_stored_rows_and_a_refill_finds_only_those_games(engine):
    repository = PlayerTrackingRepository(engine)
    repository.replace_game(SEASON, "0022501192", date(2026, 4, 12), _rows(), FETCHED)
    with engine.begin() as connection:
        for name in FIELD_COLUMNS:
            connection.execute(text(f"ALTER TABLE player_game_tracking DROP COLUMN {name}"))
        connection.execute(text("DELETE FROM schema_migrations WHERE version = 92"))

    assert run_migrations(engine).applied == ("092_player_tracking_fields",)
    assert repository.game_ids_missing_fields(SEASON) == {"0022501192"}

    walter = {**_rows()[0], "touches": 22, "dist_miles": 1.8, "avg_speed": 4.5}
    assert repository.replace_game(SEASON, "0022501192", date(2026, 4, 12), [walter], LATER) is True
    assert repository.game_ids_missing_fields(SEASON) == set()
    stored = repository.for_player(SEASON, 1642266)["0022501192"]
    assert (stored["touches"], stored["dist_miles"], stored["avg_speed"], stored["passes_made"]) == (
        22,
        1.8,
        4.5,
        None,
    )


def test_overlapping_writers_of_one_game_neither_raise_nor_duplicate(engine):
    """A backfill overlapping the cron: both read an absent game, then both write it."""

    import threading

    repository = PlayerTrackingRepository(engine)
    for round_number in range(8):
        game_id = f"002250{round_number:04d}"
        barrier = threading.Barrier(4)
        outcomes = []

        def write(game_id=game_id, barrier=barrier, outcomes=outcomes):
            barrier.wait()
            try:
                outcomes.append(repository.replace_game(SEASON, game_id, date(2026, 4, 12), _rows(), FETCHED))
            except Exception as error:  # the race raised IntegrityError before the per-game lock
                outcomes.append(error)

        threads = [threading.Thread(target=write) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert sorted(outcomes, key=str) == [False, False, False, True]
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT count(*) FROM player_game_tracking WHERE game_id = :g"), {"g": game_id}
                ).scalar()
                == 2
            )


def test_concurrent_first_attempts_on_one_game_all_succeed_and_leave_one_row(engine):
    """The cron and a backfill both record the first failed attempt of a game."""

    import threading

    repository = PlayerTrackingRepository(engine)
    for round_number in range(8):
        game_id = f"002260{round_number:04d}"
        barrier = threading.Barrier(4)
        errors = []

        def record(game_id=game_id, barrier=barrier, errors=errors):
            barrier.wait()
            try:
                repository.record_attempt(SEASON, game_id, "failed", FETCHED)
            except Exception as error:  # a duplicate key before the per-game lock
                errors.append(error)

        threads = [threading.Thread(target=record) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert errors == []
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT count(*) FROM player_tracking_attempts WHERE game_id = :g"), {"g": game_id}
                ).scalar()
                == 1
            )
