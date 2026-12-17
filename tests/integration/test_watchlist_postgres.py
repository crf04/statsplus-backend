"""Postgres checks for the watchlist and changes (crf04/statsplus#558): migration
091 reruns, the watchlist limit holds under its row lock, and the changes check
row upserts so the next call starts from it."""

from __future__ import annotations

import os
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, insert, inspect, text

from app.config.settings import RuntimeSettings
from app.migrations import run_migrations
from app.models.user import User
from app.services.injury_snapshot_repository import InjurySnapshotRepository
from app.services.watchlist import WatchlistService
from tests.routes.test_watchlist import (
    AFTERNOON,
    BROWN,
    EVE,
    MORNING,
    NOW,
    TATUM,
    AthleteCatalog,
    Clock,
    Events,
    _report,
)

pytestmark = [pytest.mark.integration, pytest.mark.real_migrations]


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
    with engine.begin() as connection:
        connection.execute(insert(User.__table__).values(firebase_uid="u", email="u@example.com"))
    yield engine
    engine.dispose()


def _service(engine, clock):
    return WatchlistService(
        engine,
        athlete_catalog=AthleteCatalog(),
        event_catalog=Events(),
        injury_sources=InjurySnapshotRepository(engine),
        settings=RuntimeSettings(environment="testing"),
        clock=clock,
    )


def test_migration_091_reruns_and_the_watchlist_holds_100_on_postgres(engine):
    assert {"user_watchlist", "user_change_checks"} <= set(inspect(engine).get_table_names())
    assert run_migrations(engine).applied == ()
    service = _service(engine, Clock())

    service.add("u", [9000 + index for index in range(100)])
    over = service.add("u", [TATUM])
    removed = service.remove("u", [9000, 9000])

    assert [result["status"] for result in over["results"]] == ["limit_reached"]
    assert [result["status"] for result in removed["results"]] == ["removed", "not_watched"]
    assert len(service.watchlist("u")["players"]) == 99


def test_the_check_row_upserts_and_the_next_call_starts_from_it_on_postgres(engine):
    clock = Clock()
    service = _service(engine, clock)
    repository = InjurySnapshotRepository(engine)
    _report(repository, NOW - timedelta(hours=25, minutes=35), EVE, ("Jayson Tatum", "BOS", "Questionable"))
    _report(repository, NOW - timedelta(hours=8), MORNING, ("Jayson Tatum", "BOS", "Questionable"))
    _report(
        repository,
        NOW - timedelta(hours=3),
        AFTERNOON,
        ("Jayson Tatum", "BOS", "Out"),
        ("Jaylen Brown", "BOS", "Questionable"),
    )
    service.add("u", [TATUM])

    first = service.changes("u", {})
    clock.now = NOW + timedelta(minutes=5)
    second = service.changes("u", {})

    assert first["since_from"] == "default"
    assert [
        (item["player_id"], item["old_status"], item["new_status"])
        for item in first["players"][0]["teammates"]
    ] == [(BROWN, None, "Questionable")]
    assert first["players"][0]["injury"]["new_status"] == "Out"
    assert (second["since"], second["since_from"], second["changed"]) == (
        "2026-12-17T21:40:00Z",
        "last_check",
        False,
    )
