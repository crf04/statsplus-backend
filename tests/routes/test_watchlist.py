"""Watchlist and changes (crf04/statsplus#558) through the routes.

The routes run against the real :class:`WatchlistService` on a migrated SQLite
database: injury reports go in through ``InjurySnapshotRepository.add_source``
and lines through ``SportsbookQuoteStore.record_poll``, the writers the
collectors use.  Only Firebase, the Event Catalog and the Athlete Catalog are
replaced.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from threading import Event, Thread

import pytest
from sqlalchemy import create_engine, insert

from app.config.settings import RuntimeSettings
from app.migrations import run_migrations
from app.models.user import User
from app.services.injury_snapshot_repository import InjurySnapshotRepository
from app.services.sportsbook_quotes import ResolvedQuote, SportsbookQuoteStore
from app.services.watchlist import WatchlistService
from tests.support.slate_catalog import NoNeighbourEvents

TATUM, BROWN, BRUNSON, LEBRON, REAVES = 1628369, 1627759, 1628973, 2544, 1630559
WILLIAMS_OKC, WILLIAMS_PHX = 1631114, 1641000
BOS_NYK, LAL_DEN = "0022600420", "0022600421"
#: 4:40 pm Eastern on 2026-12-17.
NOW = datetime(2026, 12, 17, 21, 40, tzinfo=UTC)


class _Token:
    """Equal to any opaque ``check`` token."""

    def __eq__(self, other):
        return isinstance(other, str) and re.fullmatch(r"[A-Za-z0-9_-]{16}", other) is not None

    def __repr__(self):
        return "TOKEN"


TOKEN = _Token()


def _event(game_id, away, home, tip):
    return {
        "nba_game_id": game_id,
        "season": "2026-27",
        "scheduled_at": tip,
        "classification": "Regular Season",
        "away_team": {"id": None, "tricode": away, "name": None},
        "home_team": {"id": None, "tricode": home, "name": None},
    }


GAMES = [
    _event(BOS_NYK, "BOS", "NYK", "2026-12-18T00:30:00+00:00"),
    _event(LAL_DEN, "LAL", "DEN", "2026-12-18T03:00:00+00:00"),
]


class Events(NoNeighbourEvents):
    def count_events(self, season):
        return len(GAMES) if season == "2026-27" else 0

    def get_events_between(self, season, starts_at, ends_at):
        return [
            event
            for event in GAMES
            if season == "2026-27" and starts_at <= datetime.fromisoformat(event["scheduled_at"]) < ends_at
        ]


CATALOG = [
    {"player_id": TATUM, "display_name": "Jayson Tatum", "team_abbreviation": "BOS"},
    {"player_id": BROWN, "display_name": "Jaylen Brown", "team_abbreviation": "BOS"},
    {"player_id": BRUNSON, "display_name": "Jalen Brunson", "team_abbreviation": "NYK"},
    {"player_id": LEBRON, "display_name": "LeBron James", "team_abbreviation": "LAL"},
    {"player_id": REAVES, "display_name": "Austin Reaves", "team_abbreviation": "LAL"},
    {"player_id": WILLIAMS_OKC, "display_name": "Jalen Williams", "team_abbreviation": "OKC"},
    {"player_id": WILLIAMS_PHX, "display_name": "Jalen Williams", "team_abbreviation": "PHX"},
    *(
        {"player_id": 9000 + index, "display_name": f"Depth Player {index}", "team_abbreviation": "UTA"}
        for index in range(101)
    ),
]


class AthleteCatalog:
    def get_catalog(self, season, *, active_only=False):
        return CATALOG if season == "2026-27" else []


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'watchlist.db'}")
    run_migrations(engine)
    with engine.begin() as connection:
        connection.execute(insert(User.__table__).values(firebase_uid="u", email="u@example.com"))
    yield engine
    engine.dispose()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def reports(engine):
    return InjurySnapshotRepository(engine)


@pytest.fixture
def headers(engine, clock, reports, dependencies, authenticate):
    dependencies.watchlist_service = WatchlistService(
        engine,
        athlete_catalog=AthleteCatalog(),
        event_catalog=Events(),
        injury_sources=reports,
        settings=RuntimeSettings(environment="testing"),
        clock=clock,
    )
    return authenticate(claims={"uid": "u"})


def _row(
    name,
    team,
    status,
    report_time,
    matchup="BOS@NYK",
    reason="Injury/Illness - Left Knee; Soreness",
    game_date="2026-12-17",
):
    return {
        "entry_id": f"nba_official:{name}",
        "source_player_id": name,
        "source_player_name": name,
        "source_team_tricode": team,
        "canonical_status": status,
        "raw_status": status,
        "reason": reason,
        "source_url": "https://ak-static.cms.nba.com/referee/injury/Injury-Report.pdf",
        "game_date": game_date,
        "matchup": matchup,
        "report_time": report_time,
    }


def _report(reports, retrieved_at, report_time, *rows):
    reports.add_source(
        source="nba_official",
        raw_payload=[],
        source_entries=[_row(*row[:3], report_time, *row[3:]) for row in rows],
        retrieved_at=retrieved_at,
    )


#: 3:00 pm Eastern the day before: in force 24 hours before NOW.
EVE = "2026-12-16T15:00:00-05:00"
MORNING = "2026-12-17T08:30:00-05:00"
AFTERNOON = "2026-12-17T13:30:00-05:00"


@pytest.fixture
def three_reports(reports):
    _report(reports, datetime(2026, 12, 16, 20, 5, tzinfo=UTC), EVE, ("Jayson Tatum", "BOS", "Questionable"))
    _report(
        reports,
        datetime(2026, 12, 17, 13, 35, tzinfo=UTC),
        MORNING,
        ("Jayson Tatum", "BOS", "Questionable"),
        ("Jalen Brunson", "NYK", "Out"),
        ("LeBron James", "LAL", "Probable", "LAL@DEN"),
    )
    _report(
        reports,
        datetime(2026, 12, 17, 18, 35, tzinfo=UTC),
        AFTERNOON,
        ("Jayson Tatum", "BOS", "Out"),
        ("Jaylen Brown", "BOS", "Questionable"),
        ("Jalen Brunson", "NYK", "Out"),
        ("LeBron James", "LAL", "Probable", "LAL@DEN"),
    )


def _quote(player_id, category, book, line, over, under):
    return ResolvedQuote(player_id, category, book, line, over, under, None)


def _poll(engine, completed_at, *quotes, is_closing=False):
    SportsbookQuoteStore(engine).record_poll(
        odds_event_id="evt",
        game_id=BOS_NYK,
        started_at=completed_at,
        completed_at=completed_at,
        cost=None,
        remaining=None,
        is_closing=is_closing,
        quotes=list(quotes),
    )


PTS_OPEN = _quote(TATUM, "PTS", "draftkings", 27.5, -115, -105)
PTS_MOVED = _quote(TATUM, "PTS", "draftkings", 26.5, -110, -110)
REB_DK = _quote(TATUM, "REB", "draftkings", 8.5, -110, -110)
REB_DK_REPRICED = _quote(TATUM, "REB", "draftkings", 8.5, -125, 105)
REB_FD = _quote(TATUM, "REB", "fanduel", 8.5, -120, -110)
AST_FD = _quote(TATUM, "AST", "fanduel", 4.5, 100, -130)


@pytest.fixture
def lines(engine):
    _poll(engine, datetime(2026, 12, 16, 20, 0, tzinfo=UTC), PTS_OPEN, REB_DK)
    _poll(engine, datetime(2026, 12, 17, 14, 2, 11, tzinfo=UTC), PTS_OPEN, REB_DK, REB_FD)
    _poll(engine, datetime(2026, 12, 17, 15, 0, tzinfo=UTC), PTS_OPEN, REB_DK, REB_FD, AST_FD)
    _poll(engine, datetime(2026, 12, 17, 16, 0, tzinfo=UTC), PTS_OPEN, REB_DK_REPRICED, REB_FD, AST_FD)
    # FanDuel's rebounds line is pulled: the poll no longer carries it.
    _poll(engine, datetime(2026, 12, 17, 18, 31, 40, tzinfo=UTC), PTS_MOVED, REB_DK_REPRICED, AST_FD)


def _watch(client, headers, *players):
    return client.post("/api/user/watchlist", json={"players": list(players)}, headers=headers)


def _changes(client, headers, **body):
    return client.post("/api/user/changes", json=body, headers=headers)


TATUM_OUT = {
    "player_id": TATUM,
    "name": "Jayson Tatum",
    "team": "BOS",
    "game_id": BOS_NYK,
    "old_status": "Questionable",
    "new_status": "Out",
    "reason": "Injury/Illness - Left Knee; Soreness",
    "report_time": AFTERNOON,
}
BROWN_LISTED = {
    "player_id": BROWN,
    "name": "Jaylen Brown",
    "team": "BOS",
    "game_id": BOS_NYK,
    "old_status": None,
    "new_status": "Questionable",
    "reason": "Injury/Illness - Left Knee; Soreness",
    "report_time": AFTERNOON,
}


# --- watchlist --------------------------------------------------------------------


def test_watch_resolves_each_reference_and_lists_the_watchlist(client, headers, clock):
    added = _watch(client, headers, "Jayson Tatum", str(BROWN), "Jalen Williams", "Nobody Atall")
    clock.now = NOW + timedelta(minutes=1)
    again = _watch(client, headers, TATUM)

    assert added.status_code == 200
    assert added.get_json()["results"] == [
        {
            "input": "Jayson Tatum",
            "status": "added",
            "player": {"player_id": TATUM, "name": "Jayson Tatum", "team": "BOS"},
        },
        {
            "input": str(BROWN),
            "status": "added",
            "player": {"player_id": BROWN, "name": "Jaylen Brown", "team": "BOS"},
        },
        {
            "input": "Jalen Williams",
            "status": "ambiguous",
            "player": None,
            "candidates": [
                {"player_id": WILLIAMS_OKC, "name": "Jalen Williams", "team": "OKC"},
                {"player_id": WILLIAMS_PHX, "name": "Jalen Williams", "team": "PHX"},
            ],
        },
        {"input": "Nobody Atall", "status": "not_found", "player": None},
    ]
    assert again.get_json()["results"] == [
        {
            "input": TATUM,
            "status": "already_watched",
            "player": {"player_id": TATUM, "name": "Jayson Tatum", "team": "BOS"},
        }
    ]
    listed = client.get("/api/user/watchlist", headers=headers)
    assert listed.get_json() == {
        "players": [
            {"player_id": BROWN, "name": "Jaylen Brown", "team": "BOS", "added_at": "2026-12-17T21:40:00Z"},
            {"player_id": TATUM, "name": "Jayson Tatum", "team": "BOS", "added_at": "2026-12-17T21:40:00Z"},
        ],
        "limit": 100,
    }
    assert again.get_json()["players"] == listed.get_json()["players"]


def test_unwatch_is_idempotent_and_removes_by_id_outside_the_catalog(client, headers, engine):
    _watch(client, headers, TATUM)
    with engine.begin() as connection:
        from app.models.watchlist import WatchedPlayer

        connection.execute(
            insert(WatchedPlayer.__table__).values(
                firebase_uid="u", player_id=77, name="Retired Guy", added_at=NOW
            )
        )

    first = client.post("/api/user/watchlist/remove", json={"players": ["Jayson Tatum", 77]}, headers=headers)
    second = client.post(
        "/api/user/watchlist/remove", json={"players": ["Jayson Tatum", 77]}, headers=headers
    )

    assert first.get_json() == {
        "results": [
            {
                "input": "Jayson Tatum",
                "status": "removed",
                "player": {"player_id": TATUM, "name": "Jayson Tatum", "team": "BOS"},
            },
            {
                "input": 77,
                "status": "removed",
                "player": {"player_id": 77, "name": "Retired Guy", "team": None},
            },
        ],
        "players": [],
        "limit": 100,
    }
    assert second.get_json()["results"] == [
        {
            "input": "Jayson Tatum",
            "status": "not_watched",
            "player": {"player_id": TATUM, "name": "Jayson Tatum", "team": "BOS"},
        },
        {"input": 77, "status": "not_found", "player": None},
    ]


def test_each_user_sees_and_edits_only_their_own_watchlist(client, engine, headers, authenticate):
    with engine.begin() as connection:
        connection.execute(insert(User.__table__).values(firebase_uid="v", email="v@example.com"))
    _watch(client, headers, TATUM)
    other = authenticate(claims={"uid": "v"})
    _watch(client, other, BRUNSON)
    other_list = client.get("/api/user/watchlist", headers=other).get_json()
    own = authenticate(claims={"uid": "u"})
    removed = client.post("/api/user/watchlist/remove", json={"players": [BRUNSON]}, headers=own).get_json()

    assert [player["player_id"] for player in other_list["players"]] == [BRUNSON]
    assert removed["results"][0]["status"] == "not_watched"
    assert [player["player_id"] for player in removed["players"]] == [TATUM]


def test_the_watchlist_holds_at_most_100_players(client, headers):
    full = _watch(client, headers, *(9000 + index for index in range(100)))
    over = _watch(client, headers, 9100, TATUM)

    assert {result["status"] for result in full.get_json()["results"]} == {"added"}
    assert [result["status"] for result in over.get_json()["results"]] == ["limit_reached", "limit_reached"]
    assert len(over.get_json()["players"]) == 100


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"players": []},
        {"players": "Jayson Tatum"},
        {"players": [True]},
        {"players": [" "]},
        {"players": [1] * 101},
    ],
)
def test_a_malformed_players_list_is_invalid_input(client, headers, body):
    response = (
        _watch(client, headers)
        if body == {"players": []}
        else client.post("/api/user/watchlist", json=body, headers=headers)
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_input"
    assert response.get_json()["error"]["details"] == {"parameters": ["players"]}


# --- changes: injuries --------------------------------------------------------------


def test_the_first_check_covers_24_hours_with_watched_players_and_their_teammates(
    client, headers, three_reports
):
    _watch(client, headers, TATUM)

    response = _changes(client, headers)

    assert response.status_code == 200
    assert response.get_json() == {
        "date": "2026-12-17",
        "since": "2026-12-16T21:40:00Z",
        "since_from": "default",
        "checked_at": "2026-12-17T21:40:00Z",
        "check": TOKEN,
        "recorded": True,
        "watchlist_size": 1,
        "changed": True,
        "players": [
            {
                "player_id": TATUM,
                "name": "Jayson Tatum",
                "team": "BOS",
                "game_id": BOS_NYK,
                "injury": TATUM_OUT,
                "teammates": [BROWN_LISTED],
                "lines": [],
            }
        ],
        "injuries": [],
    }


def test_a_change_appears_once_and_a_second_check_says_nothing_changed(
    client, headers, clock, reports, three_reports
):
    _watch(client, headers, TATUM)
    _changes(client, headers)

    clock.now = NOW + timedelta(minutes=5)
    quiet = _changes(client, headers)
    _report(
        reports,
        NOW + timedelta(minutes=20),
        "2026-12-17T16:45:00-05:00",
        ("Jayson Tatum", "BOS", "Out"),
        ("Jaylen Brown", "BOS", "Out"),
        ("Jalen Brunson", "NYK", "Out"),
    )
    clock.now = NOW + timedelta(minutes=30)
    news = _changes(client, headers)
    clock.now = NOW + timedelta(minutes=35)
    after = _changes(client, headers)

    assert quiet.get_json() == {
        "date": "2026-12-17",
        "since": "2026-12-17T21:40:00Z",
        "since_from": "last_check",
        "checked_at": "2026-12-17T21:45:00Z",
        "check": TOKEN,
        "recorded": True,
        "watchlist_size": 1,
        "changed": False,
        "players": [],
        "injuries": [],
    }
    assert news.get_json()["since"] == "2026-12-17T21:45:00Z"
    assert news.get_json()["players"] == [
        {
            "player_id": TATUM,
            "name": "Jayson Tatum",
            "team": "BOS",
            "game_id": BOS_NYK,
            "injury": None,
            "teammates": [
                {
                    **BROWN_LISTED,
                    "old_status": "Questionable",
                    "new_status": "Out",
                    "report_time": "2026-12-17T16:45:00-05:00",
                }
            ],
            "lines": [],
        }
    ]
    assert after.get_json()["changed"] is False


def test_a_report_published_before_the_check_but_stored_after_it_still_appears(
    client, headers, clock, reports, three_reports
):
    _watch(client, headers, TATUM)
    _changes(client, headers)

    # Its header time (4:30 pm ET) is before the check at 4:40 pm; the refresh stored it at 4:55 pm.
    _report(
        reports,
        NOW + timedelta(minutes=15),
        "2026-12-17T16:30:00-05:00",
        ("Jayson Tatum", "BOS", "Doubtful"),
        ("Jaylen Brown", "BOS", "Questionable"),
    )
    clock.now = NOW + timedelta(minutes=20)

    assert _changes(client, headers).get_json()["players"][0]["injury"] == {
        **TATUM_OUT,
        "old_status": "Out",
        "new_status": "Doubtful",
        "report_time": "2026-12-17T16:30:00-05:00",
    }


def test_a_report_stored_after_a_check_that_had_no_report_appears(client, headers, clock, reports):
    _watch(client, headers, TATUM)
    first = _changes(client, headers)
    # Published at 4:30 pm ET, before the 4:40 pm check; stored a minute after it.
    _report(reports, NOW + timedelta(minutes=1), "2026-12-17T16:30:00-05:00", ("Jayson Tatum", "BOS", "Out"))
    clock.now = NOW + timedelta(minutes=2)

    assert first.get_json()["changed"] is False
    assert _changes(client, headers).get_json()["players"][0]["injury"] == {
        **TATUM_OUT,
        "old_status": None,
        "report_time": "2026-12-17T16:30:00-05:00",
    }


def test_the_reason_comes_from_the_report_where_the_status_changed(client, headers, reports):
    _watch(client, headers, TATUM)
    for minutes, report_time, status, reason in [
        (-120, "2026-12-17T14:40:00-05:00", "Questionable", "initial"),
        (-60, "2026-12-17T15:40:00-05:00", "Out", "transition"),
        (-30, "2026-12-17T16:10:00-05:00", "Out", "revised"),
    ]:
        _report(
            reports,
            NOW + timedelta(minutes=minutes),
            report_time,
            ("Jayson Tatum", "BOS", status, "BOS@NYK", reason),
        )

    assert _changes(client, headers).get_json()["players"][0]["injury"] == {
        **TATUM_OUT,
        "old_status": None,
        "reason": "transition",
        "report_time": "2026-12-17T15:40:00-05:00",
    }


def test_a_report_for_another_meeting_of_the_same_teams_is_not_a_change(client, headers, reports):
    _watch(client, headers, TATUM)
    _report(
        reports,
        NOW - timedelta(hours=1),
        "2026-12-17T15:40:00-05:00",
        ("Jayson Tatum", "BOS", "Out", "BOS@NYK", "Injury/Illness - Left Knee; Soreness", "2026-12-15"),
    )

    assert _changes(client, headers).get_json()["changed"] is False


def test_an_older_check_finishing_last_does_not_move_the_cursor_back(client, headers, clock, engine, reports):
    """The reviewer's race: A reads the reports, B checks and finishes, then A finishes."""

    _watch(client, headers, TATUM)
    _report(
        reports,
        NOW - timedelta(hours=2),
        "2026-12-17T14:40:00-05:00",
        ("Jayson Tatum", "BOS", "Questionable"),
    )
    _changes(client, headers)
    _report(reports, NOW + timedelta(minutes=1), "2026-12-17T16:41:00-05:00", ("Jayson Tatum", "BOS", "Out"))

    read, release = Event(), Event()
    service = WatchlistService(
        engine,
        athlete_catalog=AthleteCatalog(),
        event_catalog=Events(),
        injury_sources=PausingReports(engine, read, release),
        settings=RuntimeSettings(environment="testing"),
        clock=lambda: NOW + timedelta(minutes=2),
    )
    slow = []
    call_a = Thread(target=lambda: slow.append(service.changes("u", {})))
    call_a.start()
    assert read.wait(10)
    _report(
        reports, NOW + timedelta(minutes=3), "2026-12-17T16:43:00-05:00", ("Jayson Tatum", "BOS", "Available")
    )
    clock.now = NOW + timedelta(minutes=4)
    call_b = _changes(client, headers).get_json()
    release.set()
    call_a.join(10)
    clock.now = NOW + timedelta(minutes=5)
    call_c = _changes(client, headers).get_json()

    assert slow[0]["players"][0]["injury"]["new_status"] == "Out"
    assert call_b["players"][0]["injury"]["new_status"] == "Available"
    assert (call_c["since"], call_c["changed"]) == ("2026-12-17T21:44:00Z", False)


class PausingReports(InjurySnapshotRepository):
    """Reads the reports, then holds the call until ``release``."""

    def __init__(self, engine, read, release):
        super().__init__(engine)
        self._read, self._release = read, release

    def sources_seen_since(self, *args, **kwargs):
        sources = super().sources_seen_since(*args, **kwargs)
        self._read.set()
        assert self._release.wait(10)
        return sources


def test_since_overrides_the_stored_check(client, headers, three_reports):
    _watch(client, headers, TATUM, BRUNSON)
    _changes(client, headers)

    response = _changes(client, headers, since="2026-12-17T10:00:00-05:00")

    assert response.get_json()["since"] == "2026-12-17T15:00:00Z"
    assert response.get_json()["since_from"] == "request"
    # Against the morning report: Tatum Questionable -> Out, Brown newly listed, Brunson unchanged.
    assert response.get_json()["players"] == [
        {
            "player_id": TATUM,
            "name": "Jayson Tatum",
            "team": "BOS",
            "game_id": BOS_NYK,
            "injury": TATUM_OUT,
            "teammates": [BROWN_LISTED],
            "lines": [],
        }
    ]


def test_an_empty_watchlist_returns_every_status_change_on_the_dates_report(client, headers, three_reports):
    response = _changes(client, headers)

    assert response.get_json()["watchlist_size"] == 0
    assert response.get_json()["players"] == []
    # By game tip, team, then name.
    assert response.get_json()["injuries"] == [
        BROWN_LISTED,
        TATUM_OUT,
        {
            "player_id": BRUNSON,
            "name": "Jalen Brunson",
            "team": "NYK",
            "game_id": BOS_NYK,
            "old_status": None,
            "new_status": "Out",
            "reason": "Injury/Illness - Left Knee; Soreness",
            "report_time": MORNING,
        },
        {
            "player_id": LEBRON,
            "name": "LeBron James",
            "team": "LAL",
            "game_id": LAL_DEN,
            "old_status": None,
            "new_status": "Probable",
            "reason": "Injury/Illness - Left Knee; Soreness",
            "report_time": MORNING,
        },
    ]


def test_a_player_dropped_from_the_report_has_no_new_status(client, headers, clock, reports, three_reports):
    _watch(client, headers, BRUNSON)
    _changes(client, headers)
    _report(reports, NOW + timedelta(minutes=20), "2026-12-17T16:45:00-05:00", ("Jayson Tatum", "BOS", "Out"))
    clock.now = NOW + timedelta(minutes=30)

    assert _changes(client, headers).get_json()["players"] == [
        {
            "player_id": BRUNSON,
            "name": "Jalen Brunson",
            "team": "NYK",
            "game_id": BOS_NYK,
            "injury": {
                "player_id": BRUNSON,
                "name": "Jalen Brunson",
                "team": "NYK",
                "game_id": BOS_NYK,
                "old_status": "Out",
                "new_status": None,
                "reason": "Injury/Illness - Left Knee; Soreness",
                "report_time": "2026-12-17T16:45:00-05:00",
            },
            "teammates": [],
            "lines": [],
        }
    ]


def test_a_watched_player_without_a_game_on_the_date_has_no_entry(client, headers, three_reports):
    _watch(client, headers, WILLIAMS_OKC)

    response = _changes(client, headers)

    assert response.get_json()["changed"] is False
    assert response.get_json()["players"] == []
    assert response.get_json()["injuries"] == []


# --- changes: lines -------------------------------------------------------------------


def test_lines_posted_moved_and_pulled_since_the_check_appear_and_price_moves_do_not(
    client, headers, clock, lines
):
    _watch(client, headers, TATUM)

    first = _changes(client, headers)
    clock.now = NOW + timedelta(minutes=5)
    second = _changes(client, headers)

    assert first.get_json()["players"] == [
        {
            "player_id": TATUM,
            "name": "Jayson Tatum",
            "team": "BOS",
            "game_id": BOS_NYK,
            "injury": None,
            "teammates": [],
            "lines": [
                {
                    "kind": "posted",
                    "game_id": BOS_NYK,
                    "market": "AST",
                    "book": "fanduel",
                    "old": None,
                    "new": {"line": 4.5, "over": 100, "under": -130, "seen_at": "2026-12-17T15:00:00Z"},
                },
                {
                    "kind": "moved",
                    "game_id": BOS_NYK,
                    "market": "PTS",
                    "book": "draftkings",
                    "old": {"line": 27.5, "over": -115, "under": -105, "seen_at": "2026-12-16T20:00:00Z"},
                    "new": {"line": 26.5, "over": -110, "under": -110, "seen_at": "2026-12-17T18:31:40Z"},
                },
                {
                    "kind": "pulled",
                    "game_id": BOS_NYK,
                    "market": "REB",
                    "book": "fanduel",
                    "old": {"line": 8.5, "over": -120, "under": -110, "seen_at": "2026-12-17T14:02:11Z"},
                    "new": None,
                },
            ],
        }
    ]
    # The pull was seen by the first check, so it is not reported again.
    assert second.get_json()["changed"] is False


def test_a_line_moved_after_the_check_appears_in_the_next_one(client, headers, clock, engine, lines):
    _watch(client, headers, TATUM)
    _changes(client, headers)
    _poll(
        engine,
        NOW + timedelta(minutes=10),
        _quote(TATUM, "PTS", "draftkings", 25.5, -110, -110),
        REB_DK_REPRICED,
        AST_FD,
    )
    clock.now = NOW + timedelta(minutes=15)

    assert _changes(client, headers).get_json()["players"][0]["lines"] == [
        {
            "kind": "moved",
            "game_id": BOS_NYK,
            "market": "PTS",
            "book": "draftkings",
            "old": {"line": 26.5, "over": -110, "under": -110, "seen_at": "2026-12-17T18:31:40Z"},
            "new": {"line": 25.5, "over": -110, "under": -110, "seen_at": "2026-12-17T21:50:00Z"},
        }
    ]


def test_a_line_reposted_after_a_pull_the_check_saw_is_posted_and_its_next_pull_appears(
    client, headers, clock, engine
):
    _watch(client, headers, TATUM)
    _poll(engine, NOW - timedelta(hours=2), PTS_OPEN)
    _poll(engine, NOW - timedelta(hours=1))
    first = _changes(client, headers).get_json()
    _poll(engine, NOW + timedelta(minutes=1), PTS_OPEN)
    clock.now = NOW + timedelta(minutes=2)
    reposted = _changes(client, headers).get_json()
    _poll(engine, NOW + timedelta(minutes=3))
    clock.now = NOW + timedelta(minutes=4)
    pulled_again = _changes(client, headers).get_json()

    pts = {"kind": "pulled", "game_id": BOS_NYK, "market": "PTS", "book": "draftkings"}
    first_value = {"line": 27.5, "over": -115, "under": -105, "seen_at": "2026-12-17T19:40:00Z"}
    reposted_value = {**first_value, "seen_at": "2026-12-17T21:41:00Z"}
    assert first["players"][0]["lines"] == [{**pts, "old": first_value, "new": None}]
    assert reposted["players"][0]["lines"] == [{**pts, "kind": "posted", "old": None, "new": reposted_value}]
    assert pulled_again["players"][0]["lines"] == [{**pts, "old": reposted_value, "new": None}]


def test_a_line_reposted_by_a_closing_poll_after_a_pull_the_check_saw_is_posted(
    client, headers, clock, engine
):
    _watch(client, headers, TATUM)
    _poll(engine, NOW - timedelta(hours=2), PTS_OPEN)
    _poll(engine, NOW - timedelta(hours=1))
    _changes(client, headers)
    _poll(engine, NOW + timedelta(minutes=1), PTS_OPEN, is_closing=True)
    clock.now = NOW + timedelta(minutes=2)

    assert _changes(client, headers).get_json()["players"][0]["lines"] == [
        {
            "kind": "posted",
            "game_id": BOS_NYK,
            "market": "PTS",
            "book": "draftkings",
            "old": None,
            "new": {"line": 27.5, "over": -115, "under": -105, "seen_at": "2026-12-17T21:41:00Z"},
        }
    ]


# --- changes: re-reading an answer with from_check ---------------------------------------


def _injuries(body):
    return [
        (player["name"], player["injury"]["old_status"], player["injury"]["new_status"])
        for player in body["players"]
    ]


def test_a_re_read_returns_the_answer_and_leaves_a_later_report_to_the_next_check(
    client, headers, clock, reports
):
    """A client that showed only part of an answer reads the rest with from_check: a report stored in
    between is not consumed, so the next check still shows it."""

    _watch(client, headers, TATUM, BRUNSON)
    _report(
        reports,
        NOW - timedelta(minutes=10),
        "2026-12-17T16:30:00-05:00",
        ("Jayson Tatum", "BOS", "Questionable"),
        ("Jalen Brunson", "NYK", "Questionable"),
    )
    first = _changes(client, headers).get_json()
    _watch(client, headers, LEBRON)
    _report(
        reports,
        NOW + timedelta(minutes=1),
        "2026-12-17T16:41:00-05:00",
        ("Jayson Tatum", "BOS", "Out"),
        ("Jalen Brunson", "NYK", "Out"),
    )
    clock.now = NOW + timedelta(minutes=2)
    again = _changes(client, headers, date="2026-12-17", from_check=first["check"]).get_json()
    clock.now = NOW + timedelta(minutes=3)
    following = _changes(client, headers).get_json()

    assert _injuries(first) == [
        ("Jayson Tatum", None, "Questionable"),
        ("Jalen Brunson", None, "Questionable"),
    ]
    assert again == {**first, "recorded": False}
    assert (following["since"], following["since_from"]) == ("2026-12-17T21:40:00Z", "last_check")
    assert _injuries(following) == [
        ("Jayson Tatum", "Questionable", "Out"),
        ("Jalen Brunson", "Questionable", "Out"),
    ]


def test_a_re_read_keeps_the_baseline_of_a_check_that_found_a_late_report(client, headers, clock, reports):
    """The default call compares from the report stored at the last check; a re-read uses that same
    baseline, never the report whose header time is before ``since``."""

    _watch(client, headers, TATUM, BRUNSON)
    _report(
        reports,
        NOW - timedelta(minutes=20),
        "2026-12-17T16:00:00-05:00",
        ("Jayson Tatum", "BOS", "Questionable"),
        ("Jalen Brunson", "NYK", "Questionable"),
    )
    _changes(client, headers)
    # Published at 4:30 pm ET, before the 4:40 pm check; stored at 4:55 pm.
    _report(
        reports,
        NOW + timedelta(minutes=15),
        "2026-12-17T16:30:00-05:00",
        ("Jayson Tatum", "BOS", "Out"),
        ("Jalen Brunson", "NYK", "Out"),
    )
    clock.now = NOW + timedelta(minutes=20)
    first = _changes(client, headers).get_json()
    clock.now = NOW + timedelta(minutes=21)
    again = _changes(client, headers, from_check=first["check"]).get_json()

    assert _injuries(first) == [
        ("Jayson Tatum", "Questionable", "Out"),
        ("Jalen Brunson", "Questionable", "Out"),
    ]
    assert again == {**first, "recorded": False}


def test_a_re_read_returns_the_lines_as_they_stood_and_records_no_pull(client, headers, clock, engine, lines):
    _watch(client, headers, TATUM)
    first = _changes(client, headers).get_json()
    # After the check: Points move again and FanDuel pulls assists.
    _poll(
        engine,
        NOW + timedelta(minutes=1),
        _quote(TATUM, "PTS", "draftkings", 25.5, -110, -110),
        REB_DK_REPRICED,
    )
    clock.now = NOW + timedelta(minutes=5)
    again = _changes(client, headers, from_check=first["check"]).get_json()
    clock.now = NOW + timedelta(minutes=6)
    following = _changes(client, headers).get_json()

    assert [(line["kind"], line["market"]) for line in first["players"][0]["lines"]] == [
        ("posted", "AST"),
        ("moved", "PTS"),
        ("pulled", "REB"),
    ]
    assert again == {**first, "recorded": False}
    assert following["players"][0]["lines"] == [
        {
            "kind": "pulled",
            "game_id": BOS_NYK,
            "market": "AST",
            "book": "fanduel",
            "old": {"line": 4.5, "over": 100, "under": -130, "seen_at": "2026-12-17T15:00:00Z"},
            "new": None,
        },
        {
            "kind": "moved",
            "game_id": BOS_NYK,
            "market": "PTS",
            "book": "draftkings",
            "old": {"line": 26.5, "over": -110, "under": -110, "seen_at": "2026-12-17T18:31:40Z"},
            "new": {"line": 25.5, "over": -110, "under": -110, "seen_at": "2026-12-17T21:41:00Z"},
        },
    ]


def test_a_re_read_of_a_check_with_a_pull_already_seen_leaves_it_out(client, headers, clock, engine, lines):
    _watch(client, headers, TATUM)
    _changes(client, headers)
    clock.now = NOW + timedelta(minutes=5)
    quiet = _changes(client, headers).get_json()
    clock.now = NOW + timedelta(minutes=6)

    assert quiet["changed"] is False
    assert _changes(client, headers, from_check=quiet["check"]).get_json() == {**quiet, "recorded": False}


def _paid_poll(engine, completed_at):
    """A collector's write-ahead poll, completed at ``completed_at``; its quotes are published later."""

    return SportsbookQuoteStore(engine).record_unstored_poll(
        odds_event_id="evt",
        game_id=BOS_NYK,
        started_at=completed_at,
        completed_at=completed_at,
        outcome="complete",
        is_closing=False,
    )


def _publish(engine, poll_id, *quotes):
    SportsbookQuoteStore(engine).publish_poll(
        poll_id, game_id=BOS_NYK, is_closing=False, quotes=list(quotes), unresolved_count=0
    )


PTS_UP = _quote(TATUM, "PTS", "draftkings", 28.5, -110, -110)
PTS_OPEN_VALUE = {"line": 27.5, "over": -115, "under": -105, "seen_at": "2026-12-17T21:30:00Z"}
PTS_UP_VALUE = {"line": 28.5, "over": -110, "under": -110, "seen_at": "2026-12-17T21:39:59Z"}


def test_a_re_read_leaves_out_a_poll_completed_before_the_check_but_stored_after_it(
    client, headers, clock, engine
):
    _watch(client, headers, TATUM)
    _poll(engine, NOW - timedelta(minutes=10), PTS_OPEN)
    poll_id = _paid_poll(engine, NOW - timedelta(seconds=1))
    first = _changes(client, headers).get_json()
    _publish(engine, poll_id, PTS_UP)
    clock.now = NOW + timedelta(seconds=1)
    again = _changes(client, headers, from_check=first["check"]).get_json()

    assert first["players"][0]["lines"] == [
        {
            "kind": "posted",
            "game_id": BOS_NYK,
            "market": "PTS",
            "book": "draftkings",
            "old": None,
            "new": PTS_OPEN_VALUE,
        }
    ]
    assert again == {**first, "recorded": False}


def test_the_next_check_reports_a_poll_stored_after_the_last_one_once(client, headers, clock, engine):
    _watch(client, headers, TATUM)
    _poll(engine, NOW - timedelta(minutes=10), PTS_OPEN)
    poll_id = _paid_poll(engine, NOW - timedelta(seconds=1))
    _changes(client, headers)
    _publish(engine, poll_id, PTS_UP)
    clock.now = NOW + timedelta(minutes=1)
    following = _changes(client, headers).get_json()
    clock.now = NOW + timedelta(minutes=2)
    after = _changes(client, headers).get_json()

    assert following["players"][0]["lines"] == [
        {
            "kind": "moved",
            "game_id": BOS_NYK,
            "market": "PTS",
            "book": "draftkings",
            "old": PTS_OPEN_VALUE,
            "new": PTS_UP_VALUE,
        }
    ]
    assert after["changed"] is False


def test_from_check_reads_only_the_callers_own_recent_answers(client, engine, headers, clock, authenticate):
    with engine.begin() as connection:
        connection.execute(insert(User.__table__).values(firebase_uid="v", email="v@example.com"))
    mine = _changes(client, headers).get_json()["check"]
    theirs = _changes(client, authenticate(claims={"uid": "v"})).get_json()["check"]
    own = authenticate(claims={"uid": "u"})

    def refused(**body):
        response = _changes(client, own, **body)
        assert response.status_code == 400
        return response.get_json()["error"]["details"]["parameters"]

    assert refused(from_check=theirs) == ["from_check"]
    assert refused(from_check="no-such-check") == ["from_check"]
    assert refused(from_check=7) == ["from_check"]
    assert refused(from_check=mine, since="2026-12-17T20:00:00Z") == ["since", "from_check"]
    assert refused(from_check=mine, date="2026-12-18") == ["date", "from_check"]
    clock.now = NOW + timedelta(hours=47, minutes=59)
    assert _changes(client, own, from_check=mine).get_json()["recorded"] is False
    clock.now = NOW + timedelta(hours=48, minutes=1)
    assert refused(from_check=mine) == ["from_check"]


# --- changes: since and errors ----------------------------------------------------------


def test_a_since_older_than_48_hours_is_moved_to_48_hours(client, headers):
    response = _changes(client, headers, since="2026-12-10T00:00:00Z")

    assert response.get_json()["since"] == "2026-12-15T21:40:00Z"
    assert response.get_json()["since_from"] == "request"


@pytest.mark.parametrize(
    ("body", "parameter"),
    [
        ({"since": "2026-12-18T00:00:00Z"}, "since"),
        ({"since": "2026-12-17T10:00:00"}, "since"),
        ({"since": "yesterday"}, "since"),
        ({"date": "12/17/2026"}, "date"),
    ],
)
def test_a_bad_date_or_since_is_invalid_input_and_records_no_check(client, headers, body, parameter):
    response = _changes(client, headers, **body)

    assert response.status_code == 400
    assert response.get_json()["error"]["details"] == {"parameters": [parameter]}
    assert _changes(client, headers).get_json()["since_from"] == "default"
