"""BestBook client and parser for sportsbook player props (crf04/statsplus#530).

BestBook serves five of the books ``book_lines`` carries (DraftKings, FanDuel,
BetMGM, BetRivers, Fanatics) through a flat-rate REST API, so the collector
polls it every beat instead of spending Odds API credits.  The parser returns
the Odds API parser's own ``ParsedEventOdds`` and ``BookQuote`` under the Odds
API's book keys, so storage, closing lines and serving do not know which
source a quote came from.

The key travels only in the ``Authorization`` header.  Every error raised here
is composed from the endpoint path and a closed reason, never from an upstream
message, and a log filter strips the key from the HTTP library's logging.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import requests

from app.providers.odds_api import (
    MARKET_CATEGORIES,
    BookQuote,
    OddsEvent,
    ParsedEventOdds,
    _american,
    _line,
    _parse_time,
)

LEAGUE = "nba"
#: BestBook book id -> the Odds API bookmaker key ``book_lines`` stores.
BOOK_KEYS: Mapping[str, str] = {
    "dk": "draftkings",
    "fd": "fanduel",
    "mgm": "betmgm",
    "brs": "betrivers",
    "fan": "fanatics",
}
#: The stored book keys BestBook serves; a BestBook poll replaces only these.
SERVED_BOOKS = frozenset(BOOK_KEYS.values())
FULL_GAME = "full"
OVER, UNDER = "yes", "no"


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


def main_line(by_line: Mapping[float, Mapping[str, int | None]]) -> tuple[float, int, int] | None:
    """``(line, over, under)`` of the one line a book prices on both sides.

    ``by_line`` is one (book, player, market) group: ``{line: {side: price}}``.
    Alternate lines carry one side only.  With no two-sided line, or with
    several, there is no main line to take.
    """

    two_sided = _two_sided(by_line)
    return two_sided[0] if len(two_sided) == 1 else None


def _two_sided(by_line: Mapping[float, Mapping[str, int | None]]) -> list[tuple[float, int, int]]:
    return [
        (line, sides[OVER], sides[UNDER])
        for line, sides in by_line.items()
        if sides.get(OVER) is not None and sides.get(UNDER) is not None
    ]


def _since(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC)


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

    Only full-game lines of the eight ``MARKET_CATEGORIES`` markets from the
    five ``BOOK_KEYS`` books are read.  Each (book, player, market) group
    yields its ``main_line`` or nothing; a group without one is counted in
    ``no_main_line_omitted`` and a group with several in
    ``multi_line_omitted``.
    """

    if not isinstance(payload, Mapping) or not isinstance(payload.get("lines"), list):
        raise BestBookError("invalid_response", path="/v1/events/lines")
    groups: dict[tuple[str, str, str], dict[float, dict[str, int | None]]] = defaultdict(dict)
    since: dict[tuple[str, str, str], datetime] = {}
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
            book = BOOK_KEYS.get(book_id)
            if book is None:
                dropped.add(book_id)
                continue
            side = price.get("side")
            if side not in (OVER, UNDER):
                continue
            key = (book, name, market_key)
            groups[key].setdefault(line, {})[side] = _american(price.get("american"))
            changed = _since(price.get("since"))
            if changed is not None and (key not in since or changed > since[key]):
                since[key] = changed
    quotes: list[BookQuote] = []
    no_main = several = 0
    for (book, name, market_key), by_line in groups.items():
        main = main_line(by_line)
        if main is None:
            if _two_sided(by_line):
                several += 1
            else:
                no_main += 1
            continue
        line, over, under = main
        quotes.append(
            BookQuote(
                book=book,
                market_key=market_key,
                category=MARKET_CATEGORIES[market_key],
                player_name=name,
                line=line,
                over=over,
                under=under,
                last_update=since.get((book, name, market_key)),
            )
        )
    books_seen = {book for book, _, _ in groups}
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
            {"books": ",".join(BOOK_KEYS), "types": ",".join(MARKET_CATEGORIES)},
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
    "BOOK_KEYS",
    "SERVED_BOOKS",
    "BestBookClient",
    "BestBookError",
    "BestBookEvents",
    "BestBookLines",
    "install_log_redaction",
    "main_line",
    "parse_event_lines",
    "parse_events",
]
