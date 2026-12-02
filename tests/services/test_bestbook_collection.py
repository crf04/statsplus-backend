"""BestBook in the odds beat: five books every beat, the Odds API as fallback (crf04/statsplus#530).

BestBook's transport is a fake ``requests`` session behind the real client,
parser, resolvers and store; the Odds API is ``FakeClient``.  Lines bodies are
the probe cuts in ``tests/fixtures/bestbook`` (see ``tests/providers/test_bestbook.py``).
"""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import requests
from sqlalchemy import select

from app.config.settings import OddsApiSettings
from app.models.sportsbook_odds import OddsApiPoll, OddsApiQuotaState, SportsbookPropLatest
from app.services.odds_collection import build_odds_collection, run_once
from app.services.sportsbook_quotes import ResolvedQuote, SportsbookQuoteReader, SportsbookQuoteStore
from tests.support.odds_world import (
    ATHLETES,
    DEN,
    EVENT_ID,
    GAME_ID,
    LAL,
    LEBRON,
    NOW,
    SEASON,
    TIP,
    FakeClient,
    FakeResponse,
    build_world,
    event_row,
)
from tests.support.odds_world import load as load_odds_api

FIXTURES = Path(__file__).parents[1] / "fixtures" / "bestbook"
SECRET = "bb-fake-key-0a1b2c3d4e5f60718293a4b5c6d7e8f9"
DET, MEM = 1610612765, 1610612763
CADE = 1630595
COWARD = 1642999  # synthetic id: the rookie's NBA id is not needed here
MEM_DET = "0022600301"
MEM_DET_TIP = datetime(2026, 12, 3, 0, 10, tzinfo=UTC)
DECEMBER_NOON = datetime(2026, 12, 2, 17, 30, tzinfo=UTC)  # 12:30 ET, the probe's pull


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class Session:
    """BestBook's transport: ``/v1/events`` and ``/lines`` answers, settable per beat."""

    def __init__(self, events, lines):
        self.events = FakeResponse(200, events)
        self.lines = FakeResponse(200, lines)
        self.urls = []
        #: Called while a request is "in flight", to move a test clock.
        self.on_events = None
        self.on_lines = None

    def get(self, url, *, params=None, headers=None, timeout=None):
        self.urls.append(url)
        hook = self.on_lines if url.endswith("/lines") else self.on_events
        if hook is not None:
            hook()
        return self.lines if url.endswith("/lines") else self.events


def _rows(world, model):
    with world.engine.connect() as connection:
        return connection.execute(select(model.__table__)).mappings().all()


@pytest.fixture
def december(tmp_path):
    world = build_world(
        tmp_path,
        clock_holder=[DECEMBER_NOON],
        athletes=(
            *ATHLETES,
            (CADE, "Cade Cunningham", DET, "DET"),
            (COWARD, "Cedric Coward", MEM, "MEM"),
        ),
        extra_events=(event_row(MEM_DET, DET, "Pistons", "DET", MEM, "Grizzlies", "MEM", MEM_DET_TIP),),
    )
    return world


def test_a_beat_stores_bestbooks_main_lines_under_the_stored_book_keys(december):
    session = Session(load("events"), load("lines_mem_det"))
    result = december.coordinator(FakeClient(events=[]), bestbook=december.bestbook_collector(session)).run()

    assert (result.source, result.bestbook) == ("bestbook", "complete:collected")
    lines = SportsbookQuoteReader(december.engine).book_lines(MEM_DET, now=DECEMBER_NOON, started=False)
    assert {
        (player, category): [
            (b["book"], b["line"], b["over"], b["under"]) for b in lines[player][category]["books"]
        ]
        for player, category in ((CADE, "PTS"), (CADE, "PR"), (COWARD, "PTS"))
    } == {
        (CADE, "PTS"): [
            ("betmgm", 17.5, -105, -125),
            ("betrivers", 17.5, -108, -125),
            ("draftkings", 17.5, -115, -111),
            ("fanatics", 18.5, -105, -125),
            ("fanduel", 18.5, 100, -132),
        ],
        (CADE, "PR"): [
            ("betmgm", 20.5, -125, -105),
            ("draftkings", 21.5, -117, -113),
            ("fanatics", 22.5, 100, -135),
            ("fanduel", 22.5, -102, -128),
        ],
        (COWARD, "PTS"): [
            ("betmgm", 14.5, -140, 105),
            ("betrivers", 15.5, -110, -122),
            ("draftkings", 15.5, -102, -124),
            ("fanatics", 15.5, -115, -115),
            ("fanduel", 15.5, -128, -104),
        ],
    }
    (poll,) = _rows(december, OddsApiPoll)
    assert (
        poll["odds_event_id"],
        poll["outcome"],
        poll["cost"],
        poll["is_closing"],
        poll["quote_count"],
    ) == (
        "nba:2026-12-02-MEM-DET",
        "complete",
        None,
        False,
        14,
    )


def test_a_served_quote_is_as_old_as_the_poll_that_last_read_it(december):
    # BestBook dates DraftKings' Cunningham points prices from 11:48 ET, when
    # they first appeared; the beat at 12:55 ET reads them again.
    session = Session(load("events"), load("lines_mem_det"))
    coordinator = december.coordinator(FakeClient(events=[]), bestbook=december.bestbook_collector(session))
    coordinator.run()
    december.clock[0] = DECEMBER_NOON + timedelta(minutes=25)
    coordinator.run()

    lines = SportsbookQuoteReader(december.engine).book_lines(MEM_DET, now=december.clock[0], started=False)
    (draftkings,) = [b for b in lines[CADE]["PTS"]["books"] if b["book"] == "draftkings"]
    assert (draftkings["updated_at"], draftkings["stale"]) == ("2026-12-02T17:55:00Z", False)
    assert lines[CADE]["PTS"]["as_of"] == "2026-12-02T17:55:00Z"


def test_a_bestbook_poll_replaces_only_its_own_five_books(december):
    # The Odds API's night poll left Caesars and an older DraftKings line.
    SportsbookQuoteStore(december.engine).record_poll(
        odds_event_id="9e6c2f0a1b7d4c3e8a5f6b7c8d9e0f99",
        game_id=MEM_DET,
        started_at=DECEMBER_NOON - timedelta(hours=14),
        completed_at=DECEMBER_NOON - timedelta(hours=14),
        cost=8,
        remaining=19000,
        is_closing=False,
        quotes=[
            ResolvedQuote(CADE, "PTS", "williamhill_us", 18.5, -110, -110, None),
            ResolvedQuote(CADE, "PTS", "draftkings", 18.5, -120, -105, None),
            ResolvedQuote(CADE, "AST", "draftkings", 7.5, -110, -110, None),
        ],
    )
    session = Session(load("events"), load("lines_mem_det"))

    december.coordinator(FakeClient(events=[]), bestbook=december.bestbook_collector(session)).run()

    latest = {
        (row["market_category"], row["book"]): (float(row["line"]), row["over_price"], row["under_price"])
        for row in _rows(december, SportsbookPropLatest)
        if row["canonical_player_id"] == CADE and row["book"] in {"williamhill_us", "draftkings"}
    }
    # Caesars stays; DraftKings now reads BestBook, and its assists line, which
    # BestBook no longer carries, is gone.
    assert latest == {
        ("PTS", "williamhill_us"): (18.5, -110, -110),
        ("PTS", "draftkings"): (17.5, -115, -111),
        ("PR", "draftkings"): (21.5, -117, -113),
    }


# -- the Odds API keeps only Caesars while BestBook is healthy -------------------

LAL_DEN_EVENTS = {
    "events": [
        {
            "id": "nba:2026-10-21-LAL-DEN",
            "date": "2026-10-21",
            "league": "nba",
            "away": {"id": "LAL", "name": "Los Angeles Lakers"},
            "home": {"id": "DEN", "name": "Denver Nuggets"},
            "start": "2026-10-22T00:30:00Z",
        }
    ],
    "live": True,
}
NOTHING_POSTED = {"lines": [], "live": True}
CAESARS = frozenset({"williamhill_us"})
ODDS_API_EVENTS = load_odds_api("events")[:1]


def _break(session, failure):
    if failure == "events_401":
        session.events = FakeResponse(401, {"error": "unauthorized"})
    elif failure == "events_503":
        session.events = FakeResponse(503, None)
    elif failure == "events_not_live":
        session.events = FakeResponse(200, {**LAL_DEN_EVENTS, "live": False})
    elif failure == "lines_not_live":
        session.lines = FakeResponse(200, {**NOTHING_POSTED, "live": False})
    elif failure == "lines_404":
        session.lines = FakeResponse(404, {"error": "not found"})
    elif failure == "lines_503":
        session.lines = FakeResponse(503, None)


def _heal(session):
    session.events = FakeResponse(200, LAL_DEN_EVENTS)
    session.lines = FakeResponse(200, NOTHING_POSTED)


@pytest.mark.parametrize(
    "failure", ["events_401", "events_503", "events_not_live", "lines_not_live", "lines_404", "lines_503"]
)
def test_the_odds_api_day_polls_resume_after_fifteen_failing_minutes_and_stop_on_recovery(tmp_path, failure):
    world = build_world(tmp_path)
    notes = []
    session = Session(LAL_DEN_EVENTS, NOTHING_POSTED)
    odds_api = FakeClient()
    coordinator = world.coordinator(
        odds_api,
        bestbook=world.bestbook_collector(
            session, notify=lambda level, message: notes.append((level, message))
        ),
    )

    def beat(minutes):
        world.clock[0] = NOW + timedelta(minutes=minutes)
        return coordinator.run()

    # 11:00 ET, the day window: BestBook answers, and the Odds API's hourly
    # day poll asks for Caesars alone.
    assert beat(0).source == "bestbook"
    assert odds_api.bookmakers == [CAESARS]

    _break(session, failure)
    assert [beat(minutes).source for minutes in (5, 10, 15)] == ["bestbook"] * 3
    fell_back = beat(20)
    assert fell_back.source == "odds_api"
    assert notes[-1][0] == logging.WARNING
    assert notes[-1][1].endswith("sportsbook day lines now from odds_api")
    # 12:00 ET: the next hourly slot asks for every book.
    assert (beat(60).source, odds_api.bookmakers) == ("odds_api", [CAESARS, None])

    _heal(session)
    assert beat(65).source == "bestbook"
    # 13:00 ET: Caesars alone again.
    recovered = beat(120)
    assert (recovered.source, recovered.calls) == ("bestbook", 1)
    assert odds_api.bookmakers == [CAESARS, None, CAESARS]
    assert odds_api.event_calls == [EVENT_ID] * 3


def test_a_healthy_beat_refreshes_caesars_from_the_odds_api_beside_bestbooks_books(tmp_path):
    world = build_world(tmp_path)
    session = Session(LAL_DEN_EVENTS, _lebron_points(30.5))
    odds_api = FakeClient()

    result = world.coordinator(odds_api, bestbook=world.bestbook_collector(session)).run()

    assert (result.source, result.calls, odds_api.bookmakers) == ("bestbook", 1, [CAESARS])
    assert _lebron_points_latest(world) == [("draftkings", 30.5, False), ("williamhill_us", 27.5, False)]


def test_the_closing_snapshot_stays_with_the_odds_api_while_bestbook_is_healthy(tmp_path):
    world = build_world(tmp_path)
    session = Session(LAL_DEN_EVENTS, NOTHING_POSTED)
    odds_api = FakeClient()
    coordinator = world.coordinator(odds_api, bestbook=world.bestbook_collector(session))
    world.clock[0] = datetime(2026, 10, 22, 0, 12, tzinfo=UTC)  # tip-18 minutes: the final window
    coordinator.run()
    lines_calls = sum(url.endswith("/lines") for url in session.urls)

    world.clock[0] = datetime(2026, 10, 22, 0, 22, tzinfo=UTC)  # tip-8 minutes
    closing = coordinator.run()

    assert (closing.source, closing.calls) == ("bestbook", 1)
    # The final window's poll was Caesars alone; the closing one takes every book.
    assert odds_api.bookmakers == [CAESARS, None]
    assert sum(url.endswith("/lines") for url in session.urls) == lines_calls == 1
    assert [row["is_closing"] for row in _rows(world, OddsApiPoll) if row["odds_event_id"] == EVENT_ID] == [
        False,
        True,
    ]


def _lebron_points(line, over=-110, under=-110):
    return {
        "live": True,
        "lines": [
            {
                "type": "player_points",
                "period": "full",
                "player": {"name": "LeBron James", "team": "LAL"},
                "line": line,
                "prices": [
                    {"book": "dk", "side": "yes", "american": over},
                    {"book": "dk", "side": "no", "american": under},
                ],
            }
        ],
    }


def _lebron_points_latest(world):
    return sorted(
        (row["book"], float(row["line"]), row["is_closing"])
        for row in _rows(world, SportsbookPropLatest)
        if row["canonical_player_id"] == LEBRON and row["market_category"] == "PTS"
    )


ODDS_API_CLOSING = [
    ("betmgm", 28.5, True),
    ("draftkings", 27.5, True),
    ("fanduel", 27.5, True),
    ("williamhill_us", 27.5, True),
]


def test_bestbook_stops_at_the_scheduled_tips_closing_window_whatever_its_own_start(tmp_path):
    # BestBook lists the game ten minutes after the scheduled 00:30 UTC tip.
    world = build_world(tmp_path)
    late_start = {"events": [{**LAL_DEN_EVENTS["events"][0], "start": "2026-10-22T00:40:00Z"}], "live": True}
    session = Session(late_start, _lebron_points(30.5))
    coordinator = world.coordinator(FakeClient(), bestbook=world.bestbook_collector(session))

    for minute in (22, 27):  # tip-8 and tip-3 by the schedule; final window by BestBook's start
        world.clock[0] = datetime(2026, 10, 22, 0, minute, tzinfo=UTC)
        coordinator.run()

    assert [url for url in session.urls if url.endswith("/lines")] == []
    assert _lebron_points_latest(world) == ODDS_API_CLOSING


def test_a_bestbook_poll_never_replaces_a_taken_closing_snapshot(tmp_path):
    # The Odds API dates the game ten minutes before the scheduled 00:30 UTC
    # tip, so its closing snapshot (00:10-00:15) lands inside BestBook's final window.
    world = build_world(tmp_path)
    early = [{**ODDS_API_EVENTS[0], "commence_time": "2026-10-22T00:20:00Z"}]
    session = Session(LAL_DEN_EVENTS, _lebron_points(30.5))
    coordinator = world.coordinator(FakeClient(events=early), bestbook=world.bestbook_collector(session))

    world.clock[0] = datetime(2026, 10, 22, 0, 12, tzinfo=UTC)
    coordinator.run()
    assert _lebron_points_latest(world) == ODDS_API_CLOSING

    world.clock[0] = datetime(2026, 10, 22, 0, 17, tzinfo=UTC)
    coordinator.run()

    assert _lebron_points_latest(world) == ODDS_API_CLOSING
    assert [
        row["completed_at"] for row in _rows(world, OddsApiPoll) if row["odds_event_id"].startswith("nba:")
    ] == [datetime(2026, 10, 22, 0, 12)]


@pytest.mark.parametrize(
    ("postponed_by", "expected"),
    [
        # Two hours later is a new tip: its closing snapshot is not taken yet.
        (timedelta(hours=2), [("draftkings", 30.5, False)]),
        # Thirty minutes is the same tip: the taken closing snapshot stands.
        (timedelta(minutes=30), [("draftkings", 27.5, True)]),
    ],
)
def test_a_postponed_games_closing_snapshot_holds_only_within_an_hour_of_the_new_tip(
    tmp_path, postponed_by, expected
):
    world = build_world(tmp_path)
    SportsbookQuoteStore(world.engine).record_poll(
        odds_event_id="closing-at-the-old-tip",
        game_id=GAME_ID,
        started_at=TIP - timedelta(minutes=8),
        completed_at=TIP - timedelta(minutes=8),
        cost=8,
        remaining=19000,
        is_closing=True,
        commence_time=TIP,
        quotes=[ResolvedQuote(LEBRON, "PTS", "draftkings", 27.5, -110, -110, None)],
    )
    new_tip = TIP + postponed_by
    world.clock[0] = TIP + timedelta(minutes=5)  # before the new tip's final window
    world.catalog_service.repository.publish(
        SEASON,
        pd.DataFrame([event_row(GAME_ID, DEN, "Nuggets", "DEN", LAL, "Lakers", "LAL", new_tip)]),
        world.clock[0],
    )
    events = deepcopy(LAL_DEN_EVENTS)
    events["events"][0]["start"] = new_tip.isoformat()
    session = Session(events, _lebron_points(30.5))

    world.coordinator(FakeClient(events=[]), bestbook=world.bestbook_collector(session)).run()

    assert _lebron_points_latest(world) == expected


def test_a_caesars_poll_that_omits_a_line_removes_caesars_row_and_keeps_draftkings(tmp_path):
    world = build_world(tmp_path)
    odds_api = FakeClient()
    coordinator = world.coordinator(
        odds_api, bestbook=world.bestbook_collector(Session(LAL_DEN_EVENTS, _lebron_points(30.5)))
    )
    coordinator.run()
    assert _lebron_points_latest(world) == [("draftkings", 30.5, False), ("williamhill_us", 27.5, False)]

    odds_api.odds = deepcopy(odds_api.odds)
    books = {book["key"]: book for book in odds_api.odds["bookmakers"]}
    # Caesars now posts LeBron's rebounds and no longer his points.
    books["williamhill_us"]["markets"] = [
        market for market in books["draftkings"]["markets"] if market["key"] == "player_rebounds"
    ]
    world.clock[0] = NOW + timedelta(hours=1)
    coordinator.run()

    assert odds_api.bookmakers == [CAESARS, CAESARS]
    assert _lebron_points_latest(world) == [("draftkings", 30.5, False)]
    assert [
        (row["book"], float(row["line"]))
        for row in _rows(world, SportsbookPropLatest)
        if row["canonical_player_id"] == LEBRON and row["market_category"] == "REB"
    ] == [("williamhill_us", 7.5)]


def _bestbook_polls(world):
    return [row for row in _rows(world, OddsApiPoll) if row["odds_event_id"].startswith("nba:")]


TIP_MINUS_10M30S = datetime(2026, 10, 22, 0, 19, 30, tzinfo=UTC)  # the final window
TIP_MINUS_9M30S = datetime(2026, 10, 22, 0, 20, 30, tzinfo=UTC)  # the closing window


def test_a_game_whose_closing_window_opens_during_discovery_is_never_requested(tmp_path):
    world = build_world(tmp_path, clock_holder=[TIP_MINUS_10M30S])
    session = Session(LAL_DEN_EVENTS, _lebron_points(30.5))
    session.on_events = lambda: world.clock.__setitem__(0, TIP_MINUS_9M30S)
    coordinator = world.coordinator(FakeClient(), bestbook=world.bestbook_collector(session))

    coordinator.run()

    assert session.urls == ["https://api.bestbook.app/v1/events"]
    assert (_bestbook_polls(world), _lebron_points_latest(world)) == ([], [])


def test_lines_answered_after_the_closing_window_opens_are_never_stored(tmp_path):
    world = build_world(tmp_path, clock_holder=[TIP_MINUS_10M30S])
    session = Session(LAL_DEN_EVENTS, _lebron_points(30.5))
    session.on_lines = lambda: world.clock.__setitem__(0, TIP_MINUS_9M30S)
    coordinator = world.coordinator(FakeClient(), bestbook=world.bestbook_collector(session))

    coordinator.run()

    assert session.urls == [
        "https://api.bestbook.app/v1/events",
        "https://api.bestbook.app/v1/events/nba:2026-10-21-LAL-DEN/lines",
    ]
    assert (_bestbook_polls(world), _lebron_points_latest(world)) == ([], [])


# -- without a key nothing changes ---------------------------------------------------


def _dependencies(world):
    return SimpleNamespace(
        engine=world.engine,
        event_resolver=world.event_resolver,
        event_mapping_repository=world.event_repository,
        athlete_catalog_service=world.athlete_catalog,
        athlete_mapping_repository=world.athlete_repository,
        event_catalog_service=world.catalog_service,
    )


def _settings(**bestbook):
    return SimpleNamespace(
        odds_api=OddsApiSettings(enabled=True, api_key="k" * 24, regions="us", **bestbook),
        nba=SimpleNamespace(current_season=SEASON),
    )


def test_without_a_bestbook_key_the_odds_api_polls_the_day_as_before(tmp_path, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("BestBook was called without a key")

    monkeypatch.setattr(requests.Session, "get", no_network)
    world = build_world(tmp_path)
    odds_api = FakeClient()
    coordinator = build_odds_collection(_dependencies(world), _settings(), client=odds_api)
    coordinator.clock = lambda: world.clock[0]

    result = coordinator.run()

    assert (result.status, result.calls, result.source, result.bestbook) == ("complete", 1, "odds_api", "off")
    assert odds_api.event_calls == [EVENT_ID]
    assert [row["state_key"] for row in _rows(world, OddsApiQuotaState)] == ["odds"]


def test_with_a_bestbook_key_the_same_beat_leaves_only_caesars_to_the_odds_api(tmp_path, monkeypatch):
    sent = []

    def bestbook(self, url, **kwargs):
        sent.append((url, kwargs["headers"]))
        return FakeResponse(200, NOTHING_POSTED if url.endswith("/lines") else LAL_DEN_EVENTS)

    monkeypatch.setattr(requests.Session, "get", bestbook)
    world = build_world(tmp_path)
    odds_api = FakeClient()
    coordinator = build_odds_collection(
        _dependencies(world), _settings(bestbook_api_key=SECRET), client=odds_api
    )
    coordinator.clock = lambda: world.clock[0]
    coordinator.bestbook.clock = lambda: world.clock[0]

    result = coordinator.run()

    assert (result.calls, result.source, result.bestbook) == (1, "bestbook", "complete:collected")
    assert (odds_api.event_calls, odds_api.bookmakers) == ([EVENT_ID], [CAESARS])
    assert sent == [
        ("https://api.bestbook.app/v1/events", {"Authorization": f"Bearer {SECRET}"}),
        (
            "https://api.bestbook.app/v1/events/nba:2026-10-21-LAL-DEN/lines",
            {"Authorization": f"Bearer {SECRET}"},
        ),
    ]


# -- the key never reaches a log -------------------------------------------------------


def test_a_bestbook_fault_logs_without_the_key_and_the_odds_api_still_runs(tmp_path, caplog):
    world = build_world(tmp_path)
    odds_api = FakeClient()
    collector = world.bestbook_collector(Session(LAL_DEN_EVENTS, NOTHING_POSTED), key=SECRET)
    coordinator = world.coordinator(
        odds_api,
        odds_settings=OddsApiSettings(enabled=True, api_key="k" * 24, regions="us", bestbook_api_key=SECRET),
        bestbook=collector,
    )

    def explode(*args, **kwargs):
        raise RuntimeError(f"upstream echoed Bearer {SECRET}")

    collector.run = explode
    with caplog.at_level(logging.DEBUG):
        result = coordinator.run()

    assert (result.bestbook, result.source, result.calls) == ("failed:unexpected_error", "odds_api", 1)
    assert "BestBook collection failed: RuntimeError" in caplog.text
    assert SECRET not in caplog.text


def test_an_unexpected_beat_failure_logs_without_the_bestbook_key(tmp_path, caplog):
    world = build_world(tmp_path)
    coordinator = world.coordinator(
        FakeClient(),
        odds_settings=OddsApiSettings(enabled=True, api_key="k" * 24, regions="us", bestbook_api_key=SECRET),
    )

    def explode():
        raise RuntimeError(f"token {SECRET} rejected")

    coordinator.run = explode
    with caplog.at_level(logging.ERROR):
        result = run_once(coordinator)

    assert (result.status, result.reason) == ("failed", "unexpected_error")
    assert "Odds API collection attempt failed: RuntimeError: token [REDACTED] rejected" in caplog.text
    assert SECRET not in caplog.text
