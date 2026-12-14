"""BestBook sportsbook lines inside the odds beat (crf04/statsplus#530, #533).

Every beat lists BestBook's NBA events, maps them to canonical games, and
stores the main lines of each game in a window BestBook serves (night, day,
final, and the closing window until the game's closing snapshot exists),
under the Odds API's book keys and through the same store.  The odds
coordinator runs this first, under its own lease, and then asks
``line_source`` whether the Odds API polls those windows or skips them.

BestBook's health is one persisted fact: when it last answered a whole beat
live (row ``bestbook`` of ``odds_api_quota_state``, column ``observed_at``).
Every beat re-derives the source from that row and the clock, so a run that
crashes anywhere converges on the next one.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from app.domain.utc import assume_utc
from app.models.sportsbook_odds import OddsApiQuotaState
from app.providers.bestbook import SERVED_BOOKS, BestBookClient, BestBookError, BestBookLines
from app.services.odds_identity import MappedEvent, OddsEventMapper, RosterNameResolver
from app.services.odds_schedule import LineSource, bestbook_window, line_source
from app.services.sportsbook_quotes import ResolvedQuote, SportsbookQuoteStore, closed_games

PROVIDER = "bestbook"
STATE_KEY = "bestbook"


class _ClosingTaken(Exception):
    """The game's closing snapshot exists, so its latest rows are final."""


@dataclass(frozen=True, slots=True)
class BestBookOutcome:
    """Bounded, operator-safe summary of BestBook's part of one beat."""

    #: complete | no_work | partial (a due game's lines failed, the others
    #: were fetched) | failed.  Only complete and no_work are healthy.
    status: str
    reason: str
    calls: int = 0
    quotes: int = 0
    unresolved_players: int = 0
    omitted_groups: int = 0
    #: Who polls BestBook's windows after this beat.
    source: LineSource = LineSource.ODDS_API

    @property
    def healthy(self) -> bool:
        """Events were listed live and every due game's lines answered live."""

        return self.status in ("complete", "no_work")


class BestBookCollector:
    def __init__(
        self,
        engine: Engine,
        *,
        client: BestBookClient,
        event_mapper: OddsEventMapper,
        name_resolver: RosterNameResolver,
        store: SportsbookQuoteStore,
        clock: Callable[[], datetime],
        notify: Callable[[int, str], None],
    ) -> None:
        self.engine = engine
        self.client = client
        self.event_mapper = event_mapper
        self.name_resolver = name_resolver
        self.store = store
        self.clock = clock
        self.notify = notify

    def run(
        self,
        now: datetime,
        *,
        fence: Callable[[Connection], None],
        renew: Callable[[], None],
    ) -> BestBookOutcome:
        """Collect what is due, record the beat, and return the line source.

        ``fence`` runs first in every write transaction and ``renew`` before
        every lines call; both raise when the caller's lease is gone.
        """

        previous = self._state()
        collected = self._collect(now, fence, renew)
        success_at = previous["observed_at"] if previous else None
        if collected.healthy:
            success_at = self.clock()
        self._save(now, collected, success_at, previous, fence)
        source = line_source(success_at, now)
        before = (
            LineSource.ODDS_API
            if previous is None
            else line_source(previous["observed_at"], assume_utc(previous["updated_at"]))
        )
        if source is not before:
            fell_back = source is LineSource.ODDS_API
            self.notify(
                logging.WARNING if fell_back else logging.INFO,
                f"BestBook {'unhealthy' if fell_back else 'healthy'} ({collected.reason}); "
                f"sportsbook lines now from {source.value}",
            )
        return replace(collected, source=source)

    def _collect(
        self,
        now: datetime,
        fence: Callable[[Connection], None],
        renew: Callable[[], None],
    ) -> BestBookOutcome:
        try:
            listed = self.client.list_events()
        except BestBookError as error:
            return BestBookOutcome("failed", error.reason)
        if not listed.live:
            return BestBookOutcome("failed", "not_live")
        mapped, _ = self.event_mapper.map(listed.events)
        calls = quotes = unresolved = omitted = 0
        status, reason = "no_work", "nothing_due"
        for item in mapped:
            # The scheduled tip, as the Odds API's closing snapshot is timed;
            # BestBook's own start can differ by minutes.
            if item.scheduled_at is None:
                continue
            tip = assume_utc(item.scheduled_at)
            if bestbook_window(tip, now) is None:
                continue
            renew()
            started = self.clock()
            # Re-checked at dispatch: discovery latency can carry a game into
            # the closing window, or out of every window.
            span = bestbook_window(tip, started)
            if span is None:
                continue
            closing = span.window.kind == "closing"
            try:
                lines = self.client.event_lines(item.event.event_id)
            except BestBookError as error:
                if error.reason == "event_not_found":
                    status, reason = "partial", error.reason
                    continue
                return BestBookOutcome("failed", error.reason, calls, quotes, unresolved, omitted)
            calls += 1
            if not lines.live:
                return BestBookOutcome("failed", "not_live", calls, quotes, unresolved, omitted)
            # And at completion: lines requested before the closing window
            # and answered in it are dropped, not stored as a pregame read,
            # and a closing read answered after the window is not a close.
            received = self.clock()
            after = bestbook_window(tip, received)
            if after is None or (after.window.kind == "closing") != closing:
                continue
            try:
                stored, missing = self._store(item, tip, lines, started, received, fence, closing=closing)
            except _ClosingTaken:
                continue
            quotes += stored
            unresolved += missing
            omitted += lines.parsed.no_main_line_omitted + lines.parsed.multi_line_omitted
            if status == "no_work":
                status, reason = "complete", "collected"
        if calls:
            self.notify(
                logging.INFO,
                f"BestBook cycle calls={calls} quotes={quotes} unresolved_players={unresolved} "
                f"omitted_groups={omitted}",
            )
        return BestBookOutcome(status, reason, calls, quotes, unresolved, omitted)

    def _store(
        self,
        item: MappedEvent,
        tip: datetime,
        lines: BestBookLines,
        started: datetime,
        received: datetime,
        fence: Callable[[Connection], None],
        *,
        closing: bool,
    ) -> tuple[int, int]:
        """Store one game's lines, as its closing snapshot when ``closing``
        and populated; raises ``_ClosingTaken``, storing nothing, when the
        game's closing snapshot exists by the time the write commits."""

        def guarded(connection: Connection) -> None:
            fence(connection)
            if closed_games(connection, {item.game_id: tip}):
                raise _ClosingTaken()

        parsed = lines.parsed
        resolved = self._resolve(item, {quote.player_name for quote in parsed.quotes}, lines)
        quotes = [
            ResolvedQuote(
                canonical_player_id=resolved[quote.player_name],
                category=quote.category,
                book=quote.book,
                line=quote.line,
                over=quote.over,
                under=quote.under,
                last_update=quote.last_update,
            )
            for quote in parsed.quotes
            if quote.player_name in resolved
        ]
        missing = len({quote.player_name for quote in parsed.quotes}) - len(resolved)
        populated = parsed.bookmaker_count > 0
        self.store.record_poll(
            odds_event_id=item.event.event_id,
            game_id=item.game_id,
            started_at=started,
            completed_at=received,
            cost=None,
            remaining=None,
            # A close needs stored quotes: an answer with none (nothing posted,
            # or no group with a main line) is no close, and the next beat in
            # the window retries.
            is_closing=closing and bool(quotes),
            quotes=quotes,
            unresolved_count=missing,
            # No line from any of its books: props are not posted yet, which
            # contradicts nothing stored.
            outcome="complete" if populated else "empty",
            # The scheduled tip the windows were timed from, so a close is found
            # by the game's tip even when BestBook still lists an old start.
            commence_time=tip,
            replace_latest=populated,
            books=SERVED_BOOKS,
            fence=guarded,
        )
        return len(quotes), missing

    def _resolve(self, item: MappedEvent, names: set[str], lines: BestBookLines) -> dict[str, int]:
        """Resolve names within the game's rosters, narrowed to the player's
        own team where the line names one of the game's two teams."""

        home_id, away_id = item.team_ids
        teams = {item.event.home_tricode: (home_id,), item.event.away_tricode: (away_id,)}
        by_scope: dict[tuple[int, ...], list[str]] = defaultdict(list)
        for name in sorted(names):
            by_scope[teams.get(lines.player_teams.get(name), item.team_ids)].append(name)
        resolved: dict[str, int] = {}
        for scope, group in by_scope.items():
            resolved.update(self.name_resolver.resolve(group, scope))
        return resolved

    # -- health state ------------------------------------------------------

    def source(self, now: datetime) -> LineSource:
        """The line source from the persisted health alone."""

        state = self._state()
        return line_source(state["observed_at"] if state else None, now)

    def _state(self) -> dict[str, Any] | None:
        table = OddsApiQuotaState.__table__
        with self.engine.connect() as connection:
            row = (
                connection.execute(select(table).where(table.c.state_key == STATE_KEY))
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        state = dict(row)
        state["observed_at"] = None if row["observed_at"] is None else assume_utc(row["observed_at"])
        return state

    def _save(
        self,
        now: datetime,
        collected: BestBookOutcome,
        success_at: datetime | None,
        previous: dict[str, Any] | None,
        fence: Callable[[Connection], None],
    ) -> None:
        failed = not collected.healthy
        failures = 0
        if failed:
            failures = 1 + (int(previous["consecutive_failures"] or 0) if previous else 0)
        values = {
            "observed_at": success_at,
            "consecutive_failures": failures,
            "last_failure_reason": collected.reason if failed else None,
            "updated_at": now,
        }
        table = OddsApiQuotaState.__table__
        with self.engine.begin() as connection:
            fence(connection)
            if previous is None:
                try:
                    with connection.begin_nested():
                        connection.execute(
                            insert(table).values(state_key=STATE_KEY, unresolved_total=0, **values)
                        )
                    return
                except IntegrityError:
                    pass
            connection.execute(update(table).where(table.c.state_key == STATE_KEY).values(**values))


__all__ = ["PROVIDER", "STATE_KEY", "BestBookCollector", "BestBookOutcome"]
