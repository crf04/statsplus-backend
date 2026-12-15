"""Postgres checks for pushed Minutes Slates (crf04/statsplus#534): migration 090
reruns, an identical re-push leaves the row, a changed one replaces it, and the
index reads newest first."""

from __future__ import annotations

import os
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import create_engine, inspect, select, text

from app.migrations import run_migrations
from app.models.minutes_slate import MinutesSlate
from app.services.minutes_slates import MinutesSlateService
from tests.support.minutes_slate import minutes_slate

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
    yield engine
    engine.dispose()


def _clock():
    now = [datetime(2026, 12, 10, 16, 0, tzinfo=UTC)]

    def tick():
        now[0] += timedelta(seconds=1)
        return now[0]

    return tick


def _rows(engine):
    with engine.connect() as connection:
        return connection.execute(select(MinutesSlate.__table__).order_by("slate_date")).all()


def test_migration_090_reruns_and_an_identical_push_leaves_the_row_on_postgres(engine):
    assert "minutes_slates" in inspect(engine).get_table_names()
    assert run_migrations(engine).applied == ()
    service = MinutesSlateService(engine, clock=_clock())

    service.store(date(2026, 12, 10), minutes_slate(finished=False))
    first = _rows(engine)
    service.store(date(2026, 12, 10), minutes_slate(finished=False))

    assert _rows(engine) == first
    assert first[0].updated_at == datetime(2026, 12, 10, 16, 0, 1, tzinfo=UTC)


def test_a_changed_push_replaces_the_date_and_the_index_reads_newest_first_on_postgres(engine):
    service = MinutesSlateService(engine, clock=_clock())
    service.store(date(2026, 12, 10), minutes_slate(finished=False))
    service.store(date(2026, 12, 11), minutes_slate("2026-12-11", finished=False))

    service.store(date(2026, 12, 10), minutes_slate())

    rows = _rows(engine)
    assert [row.updated_at for row in rows] == [
        datetime(2026, 12, 10, 16, 0, 3, tzinfo=UTC),
        datetime(2026, 12, 10, 16, 0, 2, tzinfo=UTC),
    ]
    assert service.index() == {
        "dates": [
            {"date": "2026-12-11", "games": 2, "flags": 1, "score": None},
            {
                "date": "2026-12-10",
                "games": 2,
                "flags": 1,
                "score": {"players": 251, "read": 4.02, "l5": 4.27, "flags": 34, "flag_hits": 25},
            },
        ],
        "record": {"players": 251, "read": 4.02, "l5": 4.27, "flags": 34, "flag_hits": 25},
    }
