"""BestBook client and parser for sportsbook player props (crf04/statsplus#530, #533).

BestBook serves eight of the books ``book_lines`` carries (DraftKings,
FanDuel, BetMGM, BetRivers, Fanatics, Hard Rock, Pinnacle and the ProphetX
exchange) through a flat-rate REST API, so the collector polls it every beat
instead of spending Odds API credits.  The parser returns the Odds API
parser's own ``ParsedEventOdds`` and ``BookQuote`` under the Odds API's book
keys, so storage, closing lines and serving do not know which source a quote
came from.

The key travels only in the ``Authorization`` header.  Every error raised here
is composed from the endpoint path and a closed reason, never from an upstream
message, and a log filter strips the key from the HTTP library's logging.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any
from urllib.parse import quote

import requests

from app.providers import odds_api
from app.providers.odds_api import (
    BookQuote,
    OddsEvent,
    ParsedEventOdds,
    _american,
    _line,
    _parse_time,
)

LEAGUE = "nba"
FULL_GAME = "full"
OVER, UNDER = "yes", "no"
#: An exchange line whose two implied probabilities sum above this carries
#: too much spread to stand for the market (crf04/statsplus#533).
MAX_OVERROUND = 1.15

#: BestBook's full-game player markets and their Matchup categories, in
#: ``book_lines`` contract order: the Odds API's eight, then five more it
#: serves at no extra cost (crf04/statsplus#544).  The Odds API keeps
#: requesting only its own eight.
MARKET_CATEGORIES: Mapping[str, str] = {
    **odds_api.MARKET_CATEGORIES,
    "player_field_goals": "FGM",
    "player_steals": "STL",
    "player_blocks": "BLK",
    "player_steals_blocks": "STKS",
    "player_turnovers": "TOV",
}

#: ``(line, over, under)``: the main line a book posts for one player and market.
MainLine = tuple[float, int, int]
#: One (book, player, market) group: ``{line: {side: price}}``.
LineGroup = Mapping[float, Mapping[str, int | None]]


class Omission(str, Enum):
    """Why a group yields no main line; both are counted, never guessed."""

    NO_MAIN_LINE = "no_main_line"
    SEVERAL = "several"


def _two_sided(by_line: LineGroup) -> list[MainLine]:
    return [
        (line, sides[OVER], sides[UNDER])
        for line, sides in by_line.items()
        if sides.get(OVER) is not None and sides.get(UNDER) is not None
    ]


def single_two_sided(by_line: LineGroup) -> MainLine | Omission:
    """A sportsbook's main line: the one line it prices on both sides.

    Alternate lines carry one side only.  With no two-sided line, or with
    several, there is no main line to take.
    """

    two_sided = _two_sided(by_line)
    if not two_sided:
        return Omission.NO_MAIN_LINE
    return two_sided[0] if len(two_sided) == 1 else Omission.SEVERAL


def _implied(price: int) -> float:
    return 100 / (price + 100) if price > 0 else -price / (-price + 100)


def closest_to_even(by_line: LineGroup) -> MainLine | Omission:
    """An exchange's main line: of the lines priced both ways with an
    overround of at most ``MAX_OVERROUND``, the one whose over and under
    implied probabilities are closest to even.  A tie is several."""

    fair = [
        (abs(_implied(over) - _implied(under)), (line, over, under))
        for line, over, under in _two_sided(by_line)
        if _implied(over) + _implied(under) <= MAX_OVERROUND
    ]
    if not fair:
        return Omission.NO_MAIN_LINE
    fair.sort(key=lambda item: item[0])
    if len(fair) > 1 and fair[0][0] == fair[1][0]:
        return Omission.SEVERAL
    return fair[0][1]


@dataclass(frozen=True, slots=True)
class Book:
    #: The Odds API bookmaker key ``book_lines`` stores the book under.
    key: str
    main_line: Callable[[LineGroup], MainLine | Omission]


#: BestBook book id -> the stored book key and how its main line is chosen.
BOOKS: Mapping[str, Book] = {
    "dk": Book("draftkings", single_two_sided),
    "fd": Book("fanduel", single_two_sided),
    "mgm": Book("betmgm", single_two_sided),
    "brs": Book("betrivers", single_two_sided),
    "fan": Book("fanatics", single_two_sided),
    "hr": Book("hardrockbet", single_two_sided),
    "pin": Book("pinnacle", single_two_sided),
    # An exchange prices several lines both ways (crf04/statsplus#533).
    "px": Book("prophetx", closest_to_even),
}
#: The stored book keys BestBook serves; a BestBook poll replaces only these.
SERVED_BOOKS = frozenset(book.key for book in BOOKS.values())


class BestBookError(Exception):
    """A failed BestBook call, described without any URL or credential.

    ``reason`` is one of ``unauthorized`` (401/403), ``event_not_found``
    (404), ``rate_limited`` (429), ``server`` (5xx), ``transport`` or
    ``invalid_response``.
    """

    def __init__(self, reason: str, *, status: int | None = None, path: str = ""):
        self.reason = reason
        self.status = status
        self.path = path
        detail = f" (HTTP {status})" if status is not None else ""
        super().__init__(f"BestBook {reason}{detail} for {path}".rstrip())


@dataclass(frozen=True, slots=True)
class BestBookEvents:
    events: tuple[OddsEvent, ...]
    #: ``False`` means BestBook's feed is stale: nothing from it is used.
    live: bool


@dataclass(frozen=True, slots=True)
class BestBookLines:
    parsed: ParsedEventOdds
    live: bool
    #: ``{player name: team tricode}`` where a line named the team.
    player_teams: Mapping[str, str]


def parse_events(payload: Any) -> BestBookEvents:
    """Decode ``/v1/events``; malformed entries are skipped."""

    if not isinstance(payload, Mapping) or not isinstance(payload.get("events"), list):
        raise BestBookError("invalid_response", path="/v1/events")
    events = []
    for item in payload["events"]:
        if not isinstance(item, Mapping):
            continue
        event_id, start = item.get("id"), _parse_time(item.get("start"))
        home, away = item.get("home"), item.get("away")
        if not isinstance(event_id, str) or start is None:
            continue
        if not isinstance(home, Mapping) or not isinstance(away, Mapping):
            continue
        home_tricode, away_tricode = home.get("id"), away.get("id")
        if not isinstance(home_tricode, str) or not isinstance(away_tricode, str):
            continue
        events.append(
            OddsEvent(
                event_id,
                start,
                str(home.get("name") or home_tricode),
                str(away.get("name") or away_tricode),
                home_tricode=home_tricode,
                away_tricode=away_tricode,
            )
        )
    return BestBookEvents(tuple(events), payload.get("live") is True)


def parse_event_lines(payload: Any) -> BestBookLines:
    """Normalize one ``/v1/events/{id}/lines`` body into main-line quotes.

    Only full-game lines of BestBook's ``MARKET_CATEGORIES`` markets from the
    ``BOOKS`` are read.  Each (book, player, market) group yields the main
    line its book's rule picks, or nothing: a group without one is counted in
    ``no_main_line_omitted`` and a group with several in
    ``multi_line_omitted``.
    """

    if not isinstance(payload, Mapping) or not isinstance(payload.get("lines"), list):
        raise BestBookError("invalid_response", path="/v1/events/lines")
    groups: dict[tuple[str, str, str], dict[float, dict[str, int | None]]] = defaultdict(dict)
    player_teams: dict[str, str] = {}
    dropped: set[str] = set()
    for item in payload["lines"]:
        if not isinstance(item, Mapping) or item.get("period") != FULL_GAME:
            continue
        market_key = item.get("type")
        player = item.get("player")
        line = _line(item.get("line"))
        if market_key not in MARKET_CATEGORIES or not isinstance(player, Mapping) or line is None:
            continue
        name = str(player.get("name") or "").strip()
        if not name:
            continue
        if isinstance(player.get("team"), str):
            player_teams[name] = player["team"]
        for price in item.get("prices") or []:
            if not isinstance(price, Mapping):
                continue
            book_id = str(price.get("book") or "")
            book = BOOKS.get(book_id)
            if book is None:
                dropped.add(book_id)
                continue
            side = price.get("side")
            if side not in (OVER, UNDER):
                continue
            groups[(book_id, name, market_key)].setdefault(line, {})[side] = _american(price.get("american"))
    quotes: list[BookQuote] = []
    no_main = several = 0
    for (book_id, name, market_key), by_line in groups.items():
        main = BOOKS[book_id].main_line(by_line)
        if main is Omission.SEVERAL:
            several += 1
            continue
        if main is Omission.NO_MAIN_LINE:
            no_main += 1
            continue
        line, over, under = main
        quotes.append(
            BookQuote(
                book=BOOKS[book_id].key,
                market_key=market_key,
                category=MARKET_CATEGORIES[market_key],
                player_name=name,
                line=line,
                over=over,
                under=under,
                # BestBook's ``since`` is when a price first appeared, not
                # when it was last confirmed: the quote dates from our poll.
                last_update=None,
            )
        )
    books_seen = {book_id for book_id, _, _ in groups}
    parsed = ParsedEventOdds(
        tuple(quotes),
        frozenset(dropped),
        several,
        bookmaker_count=len(books_seen),
        no_main_line_omitted=no_main,
    )
    return BestBookLines(parsed, payload.get("live") is True, player_teams)


class _KeyLogFilter(logging.Filter):
    def __init__(self, secret: str) -> None:
        super().__init__()
        self.secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        if self.secret in message:
            record.msg = message.replace(self.secret, "[REDACTED]")
            record.args = ()
        return True


def install_log_redaction(secret: str) -> None:
    """Strip ``secret`` from the HTTP stack's own logging (idempotent per secret)."""

    for name in ("urllib3", "urllib3.connectionpool", "requests"):
        target = logging.getLogger(name)
        if not any(isinstance(item, _KeyLogFilter) and item.secret == secret for item in target.filters):
            target.addFilter(_KeyLogFilter(secret))


class BestBookClient:
    """Thin, injectable-transport client for the two endpoints we use."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.bestbook.app",
        timeout: float = 20.0,
        session: Any | None = None,
    ) -> None:
        key = (api_key or "").strip()
        if not key:
            raise ValueError("a BestBook key is required")
        self._api_key = key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._session = session or requests.Session()
        install_log_redaction(key)

    def __repr__(self) -> str:
        return f"BestBookClient(base_url={self._base_url!r})"

    def list_events(self) -> BestBookEvents:
        return parse_events(self._get("/v1/events", {"league": LEAGUE}))

    def event_lines(self, event_id: str) -> BestBookLines:
        path = f"/v1/events/{quote(event_id, safe=':')}/lines"
        body = self._get(
            path,
            {"books": ",".join(BOOKS), "types": ",".join(MARKET_CATEGORIES)},
        )
        return parse_event_lines(body)

    def _get(self, path: str, params: Mapping[str, str]) -> Any:
        try:
            response = self._session.get(
                self._base_url + path,
                params=dict(params),
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=self._timeout,
            )
        except requests.RequestException:
            # An exception can carry the prepared request, header included.
            raise BestBookError("transport", path=path) from None
        status = int(response.status_code)
        if status in (401, 403):
            raise BestBookError("unauthorized", status=status, path=path)
        if status == 404:
            raise BestBookError("event_not_found", status=status, path=path)
        if status == 429:
            raise BestBookError("rate_limited", status=status, path=path)
        if status >= 500:
            raise BestBookError("server", status=status, path=path)
        if status != 200:
            raise BestBookError("invalid_response", status=status, path=path)
        try:
            return response.json()
        except ValueError:
            raise BestBookError("invalid_response", status=status, path=path) from None


__all__ = [
    "BOOKS",
    "MARKET_CATEGORIES",
    "MAX_OVERROUND",
    "SERVED_BOOKS",
    "BestBookClient",
    "BestBookError",
    "BestBookEvents",
    "BestBookLines",
    "Book",
    "Omission",
    "closest_to_even",
    "install_log_redaction",
    "parse_event_lines",
    "parse_events",
    "single_two_sided",
]
