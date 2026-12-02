"""Postgres checks for the sportsbook odds store (#377): migration 063,
change-only writes with real booleans and numerics, and the lease fence."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, inspect, select, text

from app.migrations import downgrade_sportsbook_odds, run_migrations
from app.models.sportsbook_odds import OddsApiPoll, SportsbookPropQuote
from app.services.sportsbook_quotes import (
    ResolvedQuote,
    SportsbookQuoteReader,
    SportsbookQuoteStore,
)

pytestmark = [pytest.mark.integration, pytest.mark.real_migrations]

T0 = datetime(2026, 10, 21, 21, 0, tzinfo=UTC)
TABLES = {"odds_api_polls", "odds_api_quota_state", "sportsbook_prop_latest", "sportsbook_prop_quotes"}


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


def test_migration_063_is_idempotent_and_reversible_on_postgres(engine):
    assert TABLES <= set(inspect(engine).get_table_names())
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM schema_migrations WHERE version = 63"))
    assert run_migrations(engine).applied == ("063_sportsbook_odds",)
    assert run_migrations(engine).applied == ()

    with engine.begin() as connection:
        downgrade_sportsbook_odds(connection)
    assert not TABLES & set(inspect(engine).get_table_names())
    assert run_migrations(engine).applied == ("063_sportsbook_odds",)
    assert TABLES <= set(inspect(engine).get_table_names())


def test_change_only_history_and_book_lines_round_trip_on_postgres(engine):
    store, reader = SportsbookQuoteStore(engine), SportsbookQuoteReader(engine)
    quotes = [
        ResolvedQuote(2544, "PTS", "draftkings", 27.5, -115, -105, T0),
        ResolvedQuote(2544, "PTS", "fanduel", 27.5, -110, -110, T0),
    ]

    def poll(at, qs, closing=False):
        return store.record_poll(
            odds_event_id="evt",
            game_id="0022600001",
            started_at=at,
            completed_at=at,
            cost=5,
            remaining=19995,
            is_closing=closing,
            quotes=qs,
        )

    assert poll(T0, quotes).history_rows == 2
    assert poll(T0 + timedelta(hours=1), quotes).history_rows == 0
    moved = [ResolvedQuote(2544, "PTS", "draftkings", 27.5, -120, -100, T0), quotes[1]]
    assert poll(T0 + timedelta(hours=2), moved).history_rows == 1
    assert poll(T0 + timedelta(hours=3), moved, closing=True).history_rows == 2

    entry = reader.book_lines("0022600001", now=T0 + timedelta(hours=4), started=True)[2544]["PTS"]
    assert entry["closing"] is True
    assert [
        (b["book"], b["line"], b["over"], b["under"], b["best_over"], b["best_under"]) for b in entry["books"]
    ] == [
        ("draftkings", 27.5, -120, -100, False, True),
        ("fanduel", 27.5, -110, -110, True, False),
    ]
    with engine.connect() as connection:
        history = connection.execute(
            select(SportsbookPropQuote.__table__.c.book, SportsbookPropQuote.__table__.c.is_closing).order_by(
                SportsbookPropQuote.__table__.c.quote_id
            )
        ).all()
    assert len(history) == 5 and sum(1 for _, closing in history if closing) == 2


def test_a_write_ahead_poll_settles_by_id_on_postgres(engine):
    store = SportsbookQuoteStore(engine)

    def unstored(event):
        return store.record_unstored_poll(
            odds_event_id=event,
            game_id="0022600001",
            started_at=T0,
            completed_at=T0,
            outcome="complete",
            is_closing=False,
            cost=5,
            remaining=19995,
            failure_reason="unpublished",
        )

    first, second = unstored("evt-1"), unstored("evt-2")
    assert first != second
    store.settle_poll(first, quote_count=10, unresolved_count=2, failure_reason=None)

    with engine.connect() as connection:
        rows = {
            r["odds_event_id"]: (r["quote_count"], r["unresolved_count"], r["failure_reason"])
            for r in connection.execute(select(OddsApiPoll.__table__)).mappings()
        }
    assert rows == {"evt-1": (10, 2, None), "evt-2": (0, 0, "unpublished")}


def test_a_write_ahead_poll_takes_its_quotes_at_its_own_time_on_postgres(engine):
    store, reader = SportsbookQuoteStore(engine), SportsbookQuoteReader(engine)
    ahead = store.record_unstored_poll(
        odds_event_id="evt",
        game_id="0022600001",
        started_at=T0,
        completed_at=T0 + timedelta(seconds=2),
        outcome="complete",
        is_closing=True,
        cost=5,
        remaining=19995,
        failure_reason="unpublished",
    )

    write = store.publish_poll(
        ahead,
        game_id="0022600001",
        is_closing=True,
        quotes=[ResolvedQuote(2544, "PTS", "draftkings", 27.5, -115, -105, None)],
        unresolved_count=1,
    )

    assert (write.poll_id, write.history_rows, write.latest_rows) == (ahead, 1, 1)
    (poll,) = _polls(engine)
    assert (poll["outcome"], poll["quote_count"], poll["unresolved_count"], poll["failure_reason"]) == (
        "complete",
        1,
        1,
        None,
    )
    entry = reader.book_lines("0022600001", now=T0 + timedelta(hours=4), started=True)[2544]["PTS"]
    assert (entry["closing"], entry["as_of"]) == (True, "2026-10-21T21:00:02Z")


def _polls(engine):
    with engine.connect() as connection:
        return connection.execute(select(OddsApiPoll.__table__)).mappings().all()


def test_bestbook_beats_store_its_books_and_persist_its_health_on_postgres(engine, tmp_path):
    from app.models.sportsbook_odds import OddsApiQuotaState, SportsbookPropLatest
    from tests.services.test_bestbook_collection import (
        ATHLETES,
        CADE,
        COWARD,
        DECEMBER_NOON,
        DET,
        MEM,
        MEM_DET,
        MEM_DET_TIP,
        Session,
        load,
    )
    from tests.support.odds_world import FakeClient, build_world, event_row

    world = build_world(
        tmp_path,
        clock_holder=[DECEMBER_NOON],
        athletes=(*ATHLETES, (CADE, "Cade Cunningham", DET, "DET"), (COWARD, "Cedric Coward", MEM, "MEM")),
        extra_events=(event_row(MEM_DET, DET, "Pistons", "DET", MEM, "Grizzlies", "MEM", MEM_DET_TIP),),
        database_url=engine.url.render_as_string(hide_password=False),
    )
    session = Session(load("events"), load("lines_mem_det"))
    coordinator = world.coordinator(FakeClient(events=[]), bestbook=world.bestbook_collector(session))

    first = coordinator.run()
    session.events = type(session.events)(503, None)
    world.clock[0] = DECEMBER_NOON + timedelta(minutes=20)
    second = coordinator.run()

    assert (first.source, second.source, second.bestbook) == ("bestbook", "odds_api", "failed:server")
    with world.engine.connect() as connection:
        state = (
            connection.execute(
                select(OddsApiQuotaState.__table__).where(OddsApiQuotaState.state_key == "bestbook")
            )
            .mappings()
            .one()
        )
        books = (
            connection.execute(
                select(SportsbookPropLatest.book).where(
                    SportsbookPropLatest.canonical_player_id == CADE,
                    SportsbookPropLatest.market_category == "PR",
                )
            )
            .scalars()
            .all()
        )
    assert (state["consecutive_failures"], state["last_failure_reason"]) == (1, "server")
    assert state["observed_at"] == DECEMBER_NOON
    assert sorted(books) == ["betmgm", "draftkings", "fanatics", "fanduel"]
