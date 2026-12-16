"""BestBook parser and client contract (crf04/statsplus#530).

The bodies in ``tests/fixtures/bestbook`` are cut from a read-only probe of the
live API on 2026-12-02 (12:30 ET): Grizzlies at Pistons, with only the lines of
Cade Cunningham (points, points + rebounds), Cedric Coward (points), one
first-quarter line and one steals line, and only the five served books plus
Pinnacle.  ``lines_two_main_lines.json`` is Kalshi's real Ausar Thompson assists
ladder, which prices four lines on both sides, relabelled as DraftKings.
The ProphetX, Hard Rock and Pinnacle bodies below are written by hand in the
same shape (crf04/statsplus#533).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests

from app.providers.bestbook import BestBookClient, BestBookError, parse_event_lines, parse_events
from tests.support.odds_world import FakeResponse

FIXTURES = Path(__file__).parents[1] / "fixtures" / "bestbook"
SECRET = "bb-fake-key-0a1b2c3d4e5f60718293a4b5c6d7e8f9"


def load(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def quotes(parsed, player, market):
    return sorted(
        (quote.book, quote.line, quote.over, quote.under)
        for quote in parsed.quotes
        if quote.player_name == player and quote.market_key == market
    )


# -- the main-line rule -----------------------------------------------------


def test_an_alternate_ladder_keeps_only_each_books_two_sided_line():
    parsed = parse_event_lines(load("lines_mem_det")).parsed

    # Cunningham's points ladder runs 9.5 to 39.5; each book prices one line both ways.
    assert quotes(parsed, "Cade Cunningham", "player_points") == [
        ("betmgm", 17.5, -105, -125),
        ("betrivers", 17.5, -108, -125),
        ("draftkings", 17.5, -115, -111),
        ("fanatics", 18.5, -105, -125),
        ("fanduel", 18.5, 100, -132),
        ("pinnacle", 17.5, -126, -105),
    ]
    (draftkings,) = [
        quote
        for quote in parsed.quotes
        if quote.book == "draftkings" and quote.player_name == "Cade Cunningham" and quote.category == "PTS"
    ]
    assert draftkings.last_update is None  # the quote dates from our poll
    assert parsed.dropped_books == frozenset()


def test_a_book_with_no_two_sided_line_is_omitted_and_counted():
    parsed = parse_event_lines(load("lines_mem_det")).parsed

    # BetRivers posts Cunningham's points + rebounds overs only.
    assert quotes(parsed, "Cade Cunningham", "player_points_rebounds") == [
        ("betmgm", 20.5, -125, -105),
        ("draftkings", 21.5, -117, -113),
        ("fanatics", 22.5, 100, -135),
        ("fanduel", 22.5, -102, -128),
    ]
    # The recorded steals line (crf04/statsplus#544): DraftKings and FanDuel
    # price it both ways; Fanatics and BetRivers post the over only.
    assert quotes(parsed, "Ausar Thompson", "player_steals") == [
        ("draftkings", 1.5, -171, 129),
        ("fanduel", 1.5, -174, 130),
    ]
    assert {quote.category for quote in parsed.quotes if quote.market_key == "player_steals"} == {"STL"}
    assert parsed.no_main_line_omitted == 3
    assert len(parsed.quotes) == 17


def test_a_group_with_two_two_sided_lines_is_omitted_and_counted():
    parsed = parse_event_lines(load("lines_two_main_lines")).parsed

    assert parsed.quotes == ()
    assert (parsed.multi_line_omitted, parsed.no_main_line_omitted) == (1, 0)


def _line(market, player, line, *prices):
    """One full-game line: ``prices`` are ``(book id, side, american)``."""

    return {
        "type": market,
        "period": "full",
        "player": {"name": player, "team": "DET"},
        "line": line,
        "prices": [{"book": book, "side": side, "american": american} for book, side, american in prices],
    }


EXCHANGE_LADDER = {
    "live": True,
    "lines": [
        # ProphetX prices four points lines both ways.  25.5 is dead even but
        # carries a 1.20 overround; 26.5 is the closest to even of the rest.
        _line("player_points", "Cade Cunningham", 24.5, ("px", "yes", -135), ("px", "no", 110)),
        _line("player_points", "Cade Cunningham", 25.5, ("px", "yes", -150), ("px", "no", -150)),
        _line("player_points", "Cade Cunningham", 26.5, ("px", "yes", -108), ("px", "no", -112)),
        _line("player_points", "Cade Cunningham", 27.5, ("px", "yes", 130), ("px", "no", -160)),
        # Its only two-sided rebounds line is overround-rejected; 8.5 is one-sided.
        _line("player_rebounds", "Cade Cunningham", 7.5, ("px", "yes", -200), ("px", "no", -200)),
        _line("player_rebounds", "Cade Cunningham", 8.5, ("px", "yes", 150)),
    ],
}


def test_prophetx_keeps_the_fair_line_closest_to_even_and_omits_a_group_with_none():
    parsed = parse_event_lines(EXCHANGE_LADDER).parsed

    assert quotes(parsed, "Cade Cunningham", "player_points") == [("prophetx", 26.5, -108, -112)]
    assert quotes(parsed, "Cade Cunningham", "player_rebounds") == []
    assert (parsed.no_main_line_omitted, parsed.multi_line_omitted) == (1, 0)


def test_prophetx_omits_a_tie_for_closest_to_even():
    body = {
        "live": True,
        "lines": [
            _line("player_assists", "Cade Cunningham", 8.5, ("px", "yes", -105), ("px", "no", -115)),
            _line("player_assists", "Cade Cunningham", 9.5, ("px", "yes", -115), ("px", "no", -105)),
        ],
    }

    parsed = parse_event_lines(body).parsed

    assert parsed.quotes == ()
    assert (parsed.no_main_line_omitted, parsed.multi_line_omitted) == (0, 1)


def test_hard_rock_and_pinnacle_store_their_one_two_sided_line_under_odds_api_keys():
    body = {
        "live": True,
        "lines": [
            _line("player_threes", "Cade Cunningham", 1.5, ("hr", "yes", -120), ("pin", "yes", 140)),
            _line(
                "player_threes",
                "Cade Cunningham",
                2.5,
                ("hr", "yes", 150),
                ("hr", "no", -190),
                ("pin", "yes", 155),
                ("pin", "no", -180),
            ),
            # Two two-sided lines from a sportsbook are still several, never guessed.
            _line("player_assists", "Cade Cunningham", 8.5, ("pin", "yes", -110), ("pin", "no", -110)),
            _line("player_assists", "Cade Cunningham", 9.5, ("pin", "yes", 120), ("pin", "no", -140)),
        ],
    }

    parsed = parse_event_lines(body).parsed

    assert quotes(parsed, "Cade Cunningham", "player_threes") == [
        ("hardrockbet", 2.5, 150, -190),
        ("pinnacle", 2.5, 155, -180),
    ]
    assert quotes(parsed, "Cade Cunningham", "player_assists") == []
    assert (parsed.bookmaker_count, parsed.multi_line_omitted) == (2, 1)


def test_lines_outside_the_full_game_or_our_markets_are_ignored():
    body = load("lines_mem_det")
    body["lines"] = [
        line for line in body["lines"] if line["period"] != "full" or line["type"] == "player_steals"
    ]
    # A yes/no market we never store (crf04/statsplus#544, out of scope).
    for line in body["lines"]:
        if line["type"] == "player_steals":
            line["type"] = "player_double_double"
    # Both are priced both ways by FanDuel, so only the filters keep them out.
    assert {(line["period"], line["type"]) for line in body["lines"]} == {
        ("1q", "player_points"),
        ("full", "player_double_double"),
    }

    parsed = parse_event_lines(body).parsed

    assert parsed.quotes == ()
    assert (parsed.bookmaker_count, parsed.no_main_line_omitted, parsed.multi_line_omitted) == (0, 0, 0)


FIVE_MORE_MARKETS = {
    "live": True,
    "lines": [
        # Each new market: an alternate one-sided line beside DraftKings' main line.
        _line("player_field_goals", "Cade Cunningham", 8.5, ("dk", "yes", -120), ("dk", "no", -110)),
        _line("player_field_goals", "Cade Cunningham", 10.5, ("dk", "yes", 170)),
        _line("player_steals", "Cade Cunningham", 1.5, ("dk", "yes", 125), ("dk", "no", -160)),
        _line("player_steals", "Cade Cunningham", 2.5, ("dk", "yes", 330)),
        _line("player_blocks", "Cade Cunningham", 0.5, ("fd", "yes", 105), ("fd", "no", -135)),
        _line("player_steals_blocks", "Cade Cunningham", 1.5, ("mgm", "yes", -140), ("mgm", "no", 110)),
        _line("player_turnovers", "Cade Cunningham", 3.5, ("pin", "yes", -102), ("pin", "no", -118)),
        _line("player_turnovers", "Cade Cunningham", 4.5, ("pin", "yes", 210)),
    ],
}


def test_the_five_more_markets_parse_to_their_categories_and_main_lines():
    parsed = parse_event_lines(FIVE_MORE_MARKETS).parsed

    assert sorted(
        (quote.market_key, quote.category, quote.book, quote.line, quote.over, quote.under)
        for quote in parsed.quotes
    ) == [
        ("player_blocks", "BLK", "fanduel", 0.5, 105, -135),
        ("player_field_goals", "FGM", "draftkings", 8.5, -120, -110),
        ("player_steals", "STL", "draftkings", 1.5, 125, -160),
        ("player_steals_blocks", "STKS", "betmgm", 1.5, -140, 110),
        ("player_turnovers", "TOV", "pinnacle", 3.5, -102, -118),
    ]
    assert (parsed.no_main_line_omitted, parsed.multi_line_omitted) == (0, 0)


def test_events_carry_our_tricodes_and_the_live_flag():
    listed = parse_events(load("events"))

    assert listed.live is True
    assert [
        (event.event_id, event.away_tricode, event.home_tricode, event.commence_time)
        for event in listed.events
    ] == [
        ("nba:2026-12-02-DEN-PHI", "DEN", "PHI", datetime(2026, 12, 3, 0, 10, tzinfo=UTC)),
        ("nba:2026-12-02-MEM-DET", "MEM", "DET", datetime(2026, 12, 3, 0, 10, tzinfo=UTC)),
    ]


# -- the client and its key ---------------------------------------------------


class Session:
    def __init__(self, response=None, error=None):
        self.response, self.error = response, error
        self.calls = []

    def get(self, url, *, params=None, headers=None, timeout=None):
        self.calls.append((url, params, headers))
        if self.error is not None:
            raise self.error
        return self.response


def test_the_key_travels_only_in_the_bearer_header():
    session = Session(FakeResponse(200, load("lines_mem_det")))

    BestBookClient(SECRET, session=session).event_lines("nba:2026-12-02-MEM-DET")

    ((url, params, headers),) = session.calls
    assert url == "https://api.bestbook.app/v1/events/nba:2026-12-02-MEM-DET/lines"
    assert params == {
        "books": "dk,fd,mgm,brs,fan,hr,pin,px",
        "types": "player_points,player_rebounds,player_assists,player_threes,"
        "player_points_rebounds_assists,player_points_rebounds,player_points_assists,"
        "player_rebounds_assists,player_field_goals,player_steals,player_blocks,"
        "player_steals_blocks,player_turnovers",
    }
    assert headers == {"Authorization": f"Bearer {SECRET}"}


def test_a_failing_transport_never_puts_the_key_in_the_error():
    session = Session(error=requests.ConnectionError(f"failed sending Authorization: Bearer {SECRET}"))

    with pytest.raises(BestBookError) as caught:
        BestBookClient(SECRET, session=session).list_events()

    assert str(caught.value) == "BestBook transport for /v1/events"
    assert SECRET not in repr(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (401, "unauthorized"),
        (403, "unauthorized"),
        (429, "rate_limited"),
        (503, "server"),
        (418, "invalid_response"),
    ],
)
def test_no_error_status_puts_the_key_in_the_error(status, reason):
    session = Session(FakeResponse(status, {"message": f"bad token {SECRET}"}))

    with pytest.raises(BestBookError) as caught:
        BestBookClient(SECRET, session=session).list_events()

    assert caught.value.reason == reason
    assert SECRET not in str(caught.value) and SECRET not in repr(caught.value)


def test_the_client_repr_hides_the_key():
    assert SECRET not in repr(BestBookClient(SECRET, session=Session()))


def test_http_library_logging_never_carries_the_key(caplog):
    BestBookClient(SECRET, session=Session())
    pool = logging.getLogger("urllib3.connectionpool")
    pool.setLevel(logging.DEBUG)

    with caplog.at_level(logging.DEBUG, logger="urllib3.connectionpool"):
        pool.debug("send: %s", f"Authorization: Bearer {SECRET}")

    assert [record.getMessage() for record in caplog.records] == ["send: Authorization: Bearer [REDACTED]"]
