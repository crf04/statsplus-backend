"""Store and read sportsbook player-prop quotes (#377).

``SportsbookQuoteStore`` writes one poll atomically: a history row only when a
book's line or price changed (plus every closing snapshot), and the
``sportsbook_prop_latest`` rows the Matchup serves.  ``SportsbookQuoteReader``
turns the latest rows of one game into the ``book_lines`` response field,
including the best-price flags.  Nothing here touches the DFS projection
archive.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.engine import Connection, Engine

from app.domain.utc import assume_utc
from app.models.sportsbook_odds import (
    OddsApiPoll,
    SportsbookPropLatest,
    SportsbookPropQuote,
)
from app.providers.bestbook import MARKET_CATEGORIES, SERVED_BOOKS
from app.providers.odds_api import BOOK_ALLOWLIST
from app.services.request_reads import read_connection

#: Every book the store holds and the readers serve: the Odds API's regulated
#: ``us`` books and BestBook's (crf04/statsplus#533).  The Odds API still
#: keeps only its own ``BOOK_ALLOWLIST``.
SPORTSBOOK_BOOKS = BOOK_ALLOWLIST | SERVED_BOOKS

#: The categories ``book_lines`` may carry, in contract order: the Odds API's
#: eight, then BestBook's FGM, STL, BLK, STKS and TOV (crf04/statsplus#544).
BOOK_LINE_CATEGORIES = tuple(MARKET_CATEGORIES.values())
#: A quote read longer ago than this before its game starts is stale
#: (crf04/statsplus#496).
BOOK_STALE_AFTER = timedelta(minutes=60)
#: A closing poll closes its game for a tip this close to the one it was
#: taken against; a postponement moves the tip further and reopens the game.
CLOSING_TIP_TOLERANCE = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class ResolvedQuote:
    """One book's quote for a canonical player, ready to store."""

    canonical_player_id: int
    category: str
    book: str
    line: float
    over: int | None
    under: int | None
    last_update: datetime | None


@dataclass(frozen=True, slots=True)
class PollWrite:
    """What one stored poll changed."""

    poll_id: int
    history_rows: int
    latest_rows: int
    removed_rows: int


class SportsbookQuoteStore:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def record_poll(
        self,
        *,
        odds_event_id: str,
        game_id: str,
        started_at: datetime,
        completed_at: datetime,
        cost: int | None,
        remaining: int | None,
        is_closing: bool,
        quotes: Sequence[ResolvedQuote],
        unresolved_count: int = 0,
        outcome: str = "complete",
        commence_time: datetime | None = None,
        replace_latest: bool = True,
        books: frozenset[str] | None = None,
        fence: Callable[[Connection], None] | None = None,
    ) -> PollWrite:
        """Store one successful response in a single transaction.

        A repeated identical quote adds no history row but still refreshes
        its latest row.  Latest rows the response no longer carries are
        removed (section 4's latest-poll omission rule) -- including when
        every quote was omitted -- unless ``replace_latest`` is false, which
        a caller uses for an upstream-empty response that only says props are
        not posted yet.  ``books`` limits that removal to the books a source
        serves, so a BestBook poll leaves the Odds API's Caesars rows alone.
        ``fence`` runs first inside the transaction and raises when the
        caller's lease is gone, so a stale worker commits nothing.
        """

        observed_at = assume_utc(completed_at)
        with self.engine.begin() as connection:
            if fence is not None:
                fence(connection)
            poll_id = connection.execute(
                insert(OddsApiPoll.__table__).values(
                    odds_event_id=odds_event_id,
                    canonical_game_id=game_id,
                    commence_time=None if commence_time is None else assume_utc(commence_time),
                    started_at=assume_utc(started_at),
                    completed_at=observed_at,
                    outcome=outcome,
                    cost=cost,
                    remaining=remaining,
                    is_closing=bool(is_closing),
                    quote_count=len(quotes),
                    unresolved_count=unresolved_count,
                )
            ).inserted_primary_key[0]
            if not quotes and not replace_latest:
                return PollWrite(int(poll_id), 0, 0, 0)
            return _store_quotes(connection, int(poll_id), game_id, observed_at, is_closing, quotes, books)

    def publish_poll(
        self,
        poll_id: int,
        *,
        game_id: str,
        is_closing: bool,
        quotes: Sequence[ResolvedQuote],
        unresolved_count: int,
        books: frozenset[str] | None = None,
        fence: Callable[[Connection], None] | None = None,
    ) -> PollWrite:
        """Attach a response's quotes to its write-ahead poll in one transaction.

        The collector records a paid poll with :meth:`record_unstored_poll`
        before anything else can fail; this settles that row's counts and
        stores the quotes, observed at the poll's ``completed_at``, under the
        same omission rule, ``books`` included, as :meth:`record_poll`.
        """

        table = OddsApiPoll.__table__
        with self.engine.begin() as connection:
            if fence is not None:
                fence(connection)
            completed_at = connection.execute(
                update(table)
                .where(table.c.poll_id == poll_id)
                .values(quote_count=len(quotes), unresolved_count=unresolved_count, failure_reason=None)
                .returning(table.c.completed_at)
            ).scalar_one()
            return _store_quotes(
                connection, poll_id, game_id, assume_utc(completed_at), is_closing, quotes, books
            )

    def record_unstored_poll(
        self,
        *,
        odds_event_id: str,
        game_id: str,
        started_at: datetime,
        completed_at: datetime | None,
        outcome: str,
        is_closing: bool,
        cost: int | None = None,
        remaining: int | None = None,
        failure_reason: str | None = None,
        unresolved_count: int = 0,
        quote_count: int = 0,
        commence_time: datetime | None = None,
        fence: Callable[[Connection], None] | None = None,
    ) -> int:
        """Record a poll that stored nothing in the sportsbook tables.

        An ``empty`` or ``failed`` poll stored no quotes at all.  The
        collector writes a paid ``complete`` poll here first, before anything
        else can fail, and then attaches its quotes with :meth:`publish_poll`
        or, for the DFS feed whose quotes go to the projection archive
        (crf04/statsplus#215), settles it with :meth:`settle_poll`.  Returns the
        poll ID.
        """

        with self.engine.begin() as connection:
            if fence is not None:
                fence(connection)
            return connection.execute(
                insert(OddsApiPoll.__table__).values(
                    odds_event_id=odds_event_id,
                    canonical_game_id=game_id,
                    commence_time=None if commence_time is None else assume_utc(commence_time),
                    started_at=assume_utc(started_at),
                    completed_at=None if completed_at is None else assume_utc(completed_at),
                    outcome=outcome,
                    cost=cost,
                    remaining=remaining,
                    is_closing=bool(is_closing),
                    failure_reason=failure_reason,
                    quote_count=quote_count,
                    unresolved_count=unresolved_count,
                )
            ).inserted_primary_key[0]

    def settle_poll(
        self,
        poll_id: int,
        *,
        quote_count: int,
        unresolved_count: int,
        failure_reason: str | None,
        fence: Callable[[Connection], None] | None = None,
    ) -> None:
        """Say what became of a poll's quotes once the caller has tried to store them."""

        table = OddsApiPoll.__table__
        with self.engine.begin() as connection:
            if fence is not None:
                fence(connection)
            connection.execute(
                update(table)
                .where(table.c.poll_id == poll_id)
                .values(
                    quote_count=quote_count,
                    unresolved_count=unresolved_count,
                    failure_reason=failure_reason,
                )
            )


def _store_quotes(
    connection: Connection,
    poll_id: int,
    game_id: str,
    observed_at: datetime,
    is_closing: bool,
    quotes: Sequence[ResolvedQuote],
    books: frozenset[str] | None = None,
) -> PollWrite:
    """Write one poll's quotes: a history row when a quote changed (or closes),
    every latest row, and removal of the latest rows of ``books`` (every book
    when ``None``) the poll no longer carries."""

    if connection.dialect.name == "postgresql":
        # One writer at a time, until commit: history rows then commit in
        # ``quote_id`` order, so a reader's newest row bounds exactly what was
        # stored (crf04/statsplus#558).
        connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('sportsbook_prop_quotes'))"))
    latest = SportsbookPropLatest.__table__
    history = SportsbookPropQuote.__table__
    existing = {
        (row.canonical_player_id, row.market_category, row.book): row
        for row in connection.execute(select(latest).where(latest.c.canonical_game_id == game_id))
    }
    history_rows: list[dict[str, Any]] = []
    seen: set[tuple[int, str, str]] = set()
    latest_writes = 0
    for quote in quotes:
        key = (quote.canonical_player_id, quote.category, quote.book)
        seen.add(key)
        values = {
            "poll_id": poll_id,
            "line": quote.line,
            "over_price": quote.over,
            "under_price": quote.under,
            "market_last_update": quote.last_update,
            "observed_at": observed_at,
            "is_closing": bool(is_closing),
        }
        previous = existing.get(key)
        changed = previous is None or (
            float(previous.line),
            previous.over_price,
            previous.under_price,
        ) != (quote.line, quote.over, quote.under)
        if changed or is_closing:
            history_rows.append(
                {
                    **values,
                    "canonical_game_id": game_id,
                    "canonical_player_id": quote.canonical_player_id,
                    "market_category": quote.category,
                    "book": quote.book,
                }
            )
        if previous is None:
            connection.execute(
                insert(latest).values(
                    canonical_game_id=game_id,
                    canonical_player_id=quote.canonical_player_id,
                    market_category=quote.category,
                    book=quote.book,
                    **values,
                )
            )
        else:
            connection.execute(
                update(latest)
                .where(
                    latest.c.canonical_game_id == game_id,
                    latest.c.canonical_player_id == quote.canonical_player_id,
                    latest.c.market_category == quote.category,
                    latest.c.book == quote.book,
                )
                .values(**values)
            )
        latest_writes += 1
    if history_rows:
        connection.execute(insert(history), history_rows)
    stale = [key for key in existing if key not in seen and (books is None or key[2] in books)]
    for player_id, category, book in stale:
        connection.execute(
            delete(latest).where(
                latest.c.canonical_game_id == game_id,
                latest.c.canonical_player_id == player_id,
                latest.c.market_category == category,
                latest.c.book == book,
            )
        )
    return PollWrite(poll_id, len(history_rows), latest_writes, len(stale))


def _decimal_odds(price: int) -> float:
    """Payout multiple of an American price, so +100 and -100 compare equal."""

    return 1 + price / 100 if price > 0 else 1 + 100 / -price


def _flag_best(prices: dict[str, int | None]) -> set[str]:
    """Books holding the best price among at least two quoting books."""

    quoted = {book: price for book, price in prices.items() if price is not None}
    if len(quoted) < 2:
        return set()
    best = max(_decimal_odds(price) for price in quoted.values())
    return {book for book, price in quoted.items() if _decimal_odds(price) == best}


def _iso_z(value: datetime) -> str:
    return assume_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def closed_games(connection: Connection, tips: Mapping[str, datetime]) -> set[str]:
    """The games of ``tips`` (``{game id: tip}``) whose closing poll is taken.

    A closing poll from any source counts (BestBook's or the Odds API's,
    complete or empty), so each game has one closing poll whoever took it.
    """

    if not tips:
        return set()
    polls = OddsApiPoll.__table__
    taken = connection.execute(
        select(polls.c.canonical_game_id, polls.c.commence_time).where(
            polls.c.canonical_game_id.in_(sorted(tips)),
            polls.c.is_closing.is_(True),
            polls.c.outcome.in_(("complete", "empty")),
        )
    )
    return {
        str(game_id)
        for game_id, commence in taken
        if commence is not None
        and abs(assume_utc(commence) - assume_utc(tips[str(game_id)])) <= CLOSING_TIP_TOLERANCE
    }


def quote_updated_at(row: Any) -> datetime:
    """When a latest row's quote was last read: the book's market update, else our poll."""

    return assume_utc(row.market_last_update or row.observed_at)


def is_stale_read(updated_at: datetime, *, now: datetime, started: bool) -> bool:
    """Whether a read is over ``BOOK_STALE_AFTER`` old while its game has not started."""

    return not started and assume_utc(now) - assume_utc(updated_at) > BOOK_STALE_AFTER


def build_market_entry(rows: Iterable[Any], *, now: datetime, started: bool) -> dict[str, Any] | None:
    """One ``book_lines`` category entry from the latest rows of one market.

    ``best_over``/``best_under`` are decided only among the fresh books that
    post the same line, higher American price wins, ties all flag, and a book
    alone at its line (or alone on that side) is never flagged.  A stale book
    (``is_stale_read`` at ``now``) is listed but never flagged.
    """

    rows = [row for row in rows if row.book in SPORTSBOOK_BOOKS]
    if not rows:
        return None
    rows.sort(key=lambda row: (float(row.line), row.book))
    stale = {row.book for row in rows if is_stale_read(quote_updated_at(row), now=now, started=started)}
    best_over: set[tuple[float, str]] = set()
    best_under: set[tuple[float, str]] = set()
    for line in {float(row.line) for row in rows}:
        same_line = [row for row in rows if float(row.line) == line and row.book not in stale]
        best_over |= {(line, book) for book in _flag_best({row.book: row.over_price for row in same_line})}
        best_under |= {(line, book) for book in _flag_best({row.book: row.under_price for row in same_line})}
    return {
        "as_of": _iso_z(max(quote_updated_at(row) for row in rows)),
        "closing": all(bool(row.is_closing) for row in rows),
        "books": [
            {
                "book": row.book,
                "line": float(row.line),
                "over": row.over_price,
                "under": row.under_price,
                "updated_at": _iso_z(quote_updated_at(row)),
                "stale": row.book in stale,
                "best_over": (float(row.line), row.book) in best_over,
                "best_under": (float(row.line), row.book) in best_under,
            }
            for row in rows
        ],
    }


class SportsbookQuoteReader:
    """Read the latest rows: one game's ``book_lines``, or several games' rows at once."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def latest_quotes(self, game_ids: Iterable[str], *, connection: Connection | None = None) -> list[Any]:
        """The served books' latest rows for every game in ``game_ids``, in one statement."""

        latest = SportsbookPropLatest.__table__
        with read_connection(self.engine, connection) as active:
            return active.execute(
                select(latest).where(
                    latest.c.canonical_game_id.in_(sorted({str(game_id) for game_id in game_ids})),
                    latest.c.book.in_(sorted(SPORTSBOOK_BOOKS)),
                    latest.c.market_category.in_(BOOK_LINE_CATEGORIES),
                )
            ).all()

    def book_lines(
        self, game_id: str, *, now: datetime, started: bool, connection: Connection | None = None
    ) -> dict[int, dict[str, dict[str, Any]]]:
        """``{canonical_player_id: {category: entry}}`` for one game, judged stale at ``now``."""

        grouped: dict[tuple[int, str], list[Any]] = {}
        for row in self.latest_quotes((game_id,), connection=connection):
            grouped.setdefault((row.canonical_player_id, row.market_category), []).append(row)
        result: dict[int, dict[str, dict[str, Any]]] = {}
        for (player_id, category), group in sorted(grouped.items()):
            entry = build_market_entry(group, now=now, started=started)
            if entry is not None:
                result.setdefault(player_id, {})[category] = entry
        return result


__all__ = [
    "BOOK_LINE_CATEGORIES",
    "BOOK_STALE_AFTER",
    "CLOSING_TIP_TOLERANCE",
    "SPORTSBOOK_BOOKS",
    "PollWrite",
    "ResolvedQuote",
    "SportsbookQuoteReader",
    "SportsbookQuoteStore",
    "build_market_entry",
    "closed_games",
    "is_stale_read",
    "quote_updated_at",
]
