"""Postgres checks for the watchlist and changes (crf04/statsplus#558): migration
091 reruns, the watchlist limit holds under its row lock, and the changes check
row upserts so the next call starts from it, and an answer re-reads exactly,
even when quote writers overlap the check."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import timedelta
from threading import Barrier, BrokenBarrierError, Event, local
from time import monotonic

import pytest
from sqlalchemy import create_engine, event, insert, inspect, text

from app.config.settings import RuntimeSettings
from app.migrations import run_migrations
from app.models.user import User
from app.services.injury_snapshot_repository import InjurySnapshotRepository
from app.services.sportsbook_quotes import ResolvedQuote, SportsbookQuoteStore
from app.services.watchlist import WatchlistService
from tests.routes.test_watchlist import (
    AFTERNOON,
    BOS_NYK,
    BROWN,
    BRUNSON,
    EVE,
    LEBRON,
    MORNING,
    NOW,
    REAVES,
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
    assert {"user_watchlist", "user_change_checks", "user_change_windows"} <= set(
        inspect(engine).get_table_names()
    )
    assert run_migrations(engine).applied == ()
    service = _service(engine, Clock())

    service.add("u", [9000 + index for index in range(100)])
    over = service.add("u", [TATUM])
    removed = service.remove("u", [9000, 9000])

    assert [result["status"] for result in over["results"]] == ["limit_reached"]
    assert [result["status"] for result in removed["results"]] == ["removed", "not_watched"]
    assert len(service.watchlist("u")["players"]) == 99


def test_two_concurrent_adds_never_pass_100_on_postgres(engine):
    """Each add's first watchlist read waits for the other's, so without the
    per-user lock both would count an empty watchlist and store 106."""

    both_read, per_thread = Barrier(2, timeout=3), local()

    @event.listens_for(engine, "before_cursor_execute")
    def meet(conn, cursor, statement, parameters, context, executemany):
        reads_watchlist = statement.lstrip().startswith("SELECT") and "FROM user_watchlist" in statement
        if reads_watchlist and not getattr(per_thread, "met", False):
            per_thread.met = True
            # Broken when the lock held the other add back; it reads after this one commits.
            with suppress(BrokenBarrierError):
                both_read.wait()

    service = _service(engine, Clock())
    batches = [
        [9000 + index for index in range(60)],
        [9060 + index for index in range(41)] + [TATUM, BROWN, BRUNSON, LEBRON, REAVES],
    ]
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda batch: service.add("u", batch), batches))
    event.remove(engine, "before_cursor_execute", meet)

    statuses = [row["status"] for result in results for row in result["results"]]
    assert len(service.watchlist("u")["players"]) == 100
    assert (statuses.count("added"), statuses.count("limit_reached")) == (100, 6)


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


def test_a_re_read_returns_the_same_answer_and_records_nothing_on_postgres(engine):
    clock = Clock()
    clock.now = NOW + timedelta(microseconds=250)
    service = _service(engine, clock)
    repository = InjurySnapshotRepository(engine)
    _report(repository, NOW - timedelta(hours=3), AFTERNOON, ("Jayson Tatum", "BOS", "Questionable"))
    service.add("u", [TATUM])
    first = service.changes("u", {})
    _report(repository, NOW + timedelta(minutes=1), AFTERNOON, ("Jayson Tatum", "BOS", "Out"))
    clock.now = NOW + timedelta(minutes=2)
    again = service.changes("u", {"from_check": first["check"]})
    following = service.changes("u", {})

    assert again == {**first, "recorded": False}
    assert following["since"] == "2026-12-17T21:40:00Z"
    assert [(item["old_status"], item["new_status"]) for item in [following["players"][0]["injury"]]] == [
        ("Questionable", "Out")
    ]


def test_a_quote_row_stored_after_the_check_stays_out_of_its_re_read_on_postgres(engine):
    """Writer A takes the lower quote id but commits after the check; writer B, started later, waits for
    A. Without that wait B commits first, the check reads up to B's higher id, and the re-read finds A."""

    clock = Clock()
    service = _service(engine, clock)
    service.add("u", [TATUM])
    store = SportsbookQuoteStore(engine)
    a_inserted, release_a, per_thread = Event(), Event(), local()

    @event.listens_for(engine, "after_cursor_execute")
    def hold(conn, cursor, statement, parameters, context, executemany):
        if getattr(per_thread, "hold", False) and statement.startswith("INSERT INTO sportsbook_prop_quotes"):
            a_inserted.set()
            release_a.wait(timeout=10)

    def write(book, line, *, hold=False):
        per_thread.hold = hold
        market = "PTS" if book == "draftkings" else "REB"
        store.record_poll(
            odds_event_id="evt",
            game_id=BOS_NYK,
            started_at=NOW - timedelta(minutes=1),
            completed_at=NOW - timedelta(minutes=1),
            cost=None,
            remaining=None,
            is_closing=False,
            quotes=[ResolvedQuote(TATUM, market, book, line, -110, -110, None)],
            books=frozenset({book}),
        )

    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(write, "draftkings", 27.5, hold=True)
        assert a_inserted.wait(timeout=5)
        b = pool.submit(write, "fanduel", 8.5)
        deadline = monotonic() + 5
        with engine.connect() as connection:
            while not b.done() and monotonic() < deadline:
                if connection.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted")).scalar():
                    break
        first = service.changes("u", {})
        release_a.set()
        a.result(timeout=10)
        b.result(timeout=10)
    event.remove(engine, "after_cursor_execute", hold)
    clock.now = NOW + timedelta(minutes=1)
    again = service.changes("u", {"from_check": first["check"]})
    following = service.changes("u", {})

    assert again == {**first, "recorded": False}
    assert first["changed"] is False
    assert [(line["kind"], line["market"]) for line in following["players"][0]["lines"]] == [
        ("posted", "PTS"),
        ("posted", "REB"),
    ]
