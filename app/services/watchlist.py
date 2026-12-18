"""A user's watched players and what changed for them since the last check (crf04/statsplus#558).

The contract is crf04/statsplus ``docs/contracts/watchlist-changes.md``.  Every
answer is read from stored data: the official injury reports the scheduled
refresh appends to ``injury_source_snapshots`` (one row per distinct report),
and the sportsbook line history in ``sportsbook_prop_quotes`` with what each
book posts now in ``sportsbook_prop_latest``.

Injury changes compare the report in force at ``since`` (the baseline) with
the newest stored report.  Line changes compare each book cell's value at
``since`` with its value now; only a change of the line number counts.  "Now"
is the newest quote row stored when the call reads, and the next call from
this check starts at that row, so a poll stored after a check belongs to the
next one even when it completed earlier.  A pull
writes no row, so a pulled line's pull time is unknown: the user's check row
records the pulled lines each call saw and when, and the next call from that
check leaves them out, and counts a row stored after a pull it saw as a re-post.

Each answer stores its window (where it started and what it read up to) under
its ``check`` token; a call with ``from_check`` replays that window exactly and
records nothing, so a client can read the rest of an answer it cut.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, Engine

from app.domain.nba_teams import canonical_nba_team_abbreviation
from app.domain.slate_time import slate_date_for_instant
from app.domain.utc import assume_utc, parse_utc_iso
from app.errors import InvalidInputError, ProviderUnavailableError
from app.models.sportsbook_odds import SportsbookPropLatest, SportsbookPropQuote
from app.models.user import User
from app.models.watchlist import ChangesCheck, ChangesWindow, WatchedPlayer
from app.services.athlete_resolver import CanonicalAthlete, catalog_athlete_matches
from app.services.injury_listing import report_status, slate_events
from app.services.matchup_injuries import INJURY_SOURCE, AthleteNameIndex
from app.services.request_reads import request_read_scope
from app.services.research_season import schedule_season
from app.services.sportsbook_quotes import SPORTSBOOK_BOOKS

WATCHLIST_LIMIT = 100
DEFAULT_LOOKBACK = timedelta(hours=24)
MAX_LOOKBACK = timedelta(hours=48)
#: The report in force at ``since`` was last seen at most this long before it
#: (the refresh pauses overnight).
_REPORT_SEEN_SLACK = timedelta(hours=24)
#: The check row's ``injury_source_id`` when that call had no report stored:
#: the next call compares against "not listed", not the header-time fallback.
_NO_REPORT = 0
#: How long a pulled line stays in the check row once seen.
_PULLED_MEMORY = timedelta(hours=72)
#: How long an answer's ``check`` re-reads its window.
WINDOW_KEPT = timedelta(hours=48)

#: A posted value: the line, then its Over and Under American prices.
Value = tuple[float, int | None, int | None]
#: One book's cell: game, player, market, book.
Cell = tuple[str, int, str, str]


def _iso_z(value: datetime) -> str:
    return assume_utc(value).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_date(value: Any, now: datetime) -> date:
    if value is None:
        return slate_date_for_instant(now)
    text = str(value)
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return _bad("date")
    # ``fromisoformat`` also takes the basic ``20261217`` form; the contract is YYYY-MM-DD.
    return parsed if parsed.isoformat() == text else _bad("date")


def _parse_since(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
    except ValueError:
        return _bad("since")
    if parsed.tzinfo is None:
        return _bad("since")
    return parsed.astimezone(UTC)


def _bad(*parameters: str) -> Any:
    messages = {
        ("date",): "The changes date must be YYYY-MM-DD.",
        ("since",): "The changes since must be an ISO 8601 timestamp with Z or an offset, not in the future.",
        ("players",): "players must be a list of 1 to 100 player ids or names.",
        (
            "from_check",
        ): "from_check must be the check of one of your changes answers from the last 48 hours.",
        ("since", "from_check"): "A changes call takes since or from_check, not both.",
        ("date", "from_check"): "from_check re-reads its own date; leave date out or pass that date.",
    }
    raise InvalidInputError(messages[parameters], public_details={"parameters": list(parameters)})


def player_references(body: Any) -> list[int | str]:
    """The body's ``players``: 1-100 integers or non-empty strings."""

    players = body.get("players") if isinstance(body, Mapping) else None
    if not isinstance(players, list) or not 1 <= len(players) <= WATCHLIST_LIMIT:
        _bad("players")
    for reference in players:
        if isinstance(reference, bool) or not isinstance(reference, (int, str)):
            _bad("players")
        if isinstance(reference, str) and not reference.strip():
            _bad("players")
    return players


@dataclass(frozen=True, slots=True)
class _Resolved:
    """A reference's player, or why it names none (``ambiguous``, ``not_found``)."""

    status: str | None
    player: dict[str, Any] | None
    candidates: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True, slots=True)
class _Listed:
    """One player's row for one of the date's games on one report."""

    player_id: int | None
    name: str
    team: str
    game_id: str
    status: str
    reason: str


@dataclass(frozen=True, slots=True)
class _Report:
    source_id: int
    report_time: str
    moment: datetime | None
    rows: Mapping[tuple[str, str, int | str], _Listed]


@dataclass(frozen=True, slots=True)
class _Sighting:
    at: datetime
    value: Value
    quote_id: int


@dataclass(frozen=True, slots=True)
class _Window:
    """What one changes answer compared: where it started and what it read up to.

    ``baseline`` is the injury source the comparison starts from (``_NO_REPORT``
    for none; ``None`` before it is resolved, picked by header time), ``newest``
    the newest source it reads (``None``: all stored), ``lines_from`` the last
    quote row the previous check read (``None``: start at ``since`` by observed
    time), ``lines_to`` the last quote row this window reads (``None``: the
    newest stored), ``seen_pulls`` the pulled cells counted as seen at the
    start, and ``pulled`` the cells pulled at ``checked_at`` (``None``: read
    what the books post now).
    """

    date: date
    since: datetime
    since_from: str
    checked_at: datetime
    watched: tuple[int, ...]
    baseline: int | None
    newest: int | None
    lines_from: int | None
    lines_to: int | None
    seen_pulls: Mapping[str, str]
    pulled: frozenset[str] | None

    def to_json(self) -> str:
        return json.dumps(
            {
                "date": self.date.isoformat(),
                "since": self.since.isoformat(),
                "since_from": self.since_from,
                "checked_at": self.checked_at.isoformat(),
                "watched": list(self.watched),
                "baseline": self.baseline,
                "newest": self.newest,
                "lines_from": self.lines_from,
                "lines_to": self.lines_to,
                "seen_pulls": sorted(self.seen_pulls.items()),
                "pulled": sorted(self.pulled or ()),
            },
            separators=(",", ":"),
        )

    @classmethod
    def from_json(cls, text: str) -> _Window:
        raw = json.loads(text)
        return cls(
            date=date.fromisoformat(raw["date"]),
            since=datetime.fromisoformat(raw["since"]),
            since_from=raw["since_from"],
            checked_at=datetime.fromisoformat(raw["checked_at"]),
            watched=tuple(raw["watched"]),
            baseline=raw["baseline"],
            newest=raw["newest"],
            lines_from=raw["lines_from"],
            lines_to=raw["lines_to"],
            seen_pulls=dict(map(tuple, raw["seen_pulls"])),
            pulled=frozenset(raw["pulled"]),
        )


def _athlete_json(athlete: CanonicalAthlete) -> dict[str, Any]:
    return {"player_id": athlete.player_id, "name": athlete.display_name, "team": athlete.team_abbreviation}


class WatchlistService:
    def __init__(
        self,
        engine: Engine,
        *,
        athlete_catalog: Any | None,
        event_catalog: Any | None,
        injury_sources: Any | None,
        settings: Any,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._engine = engine
        self._athlete_catalog = athlete_catalog
        self._event_catalog = event_catalog
        self._injury_sources = injury_sources
        self._settings = settings
        self._clock = clock or (lambda: datetime.now(UTC))

    # -- watchlist -----------------------------------------------------------

    def watchlist(self, firebase_uid: str) -> dict[str, Any]:
        now = assume_utc(self._clock())
        with self._engine.connect() as connection:
            rows = self._watched(connection, firebase_uid)
        return self._listing(rows, self._teams(slate_date_for_instant(now)))

    def add(self, firebase_uid: str, references: Sequence[int | str]) -> dict[str, Any]:
        return self._edit(firebase_uid, references, adding=True)

    def remove(self, firebase_uid: str, references: Sequence[int | str]) -> dict[str, Any]:
        return self._edit(firebase_uid, references, adding=False)

    def _edit(self, firebase_uid: str, references: Sequence[int | str], *, adding: bool) -> dict[str, Any]:
        now = assume_utc(self._clock())
        catalog = self._catalog(slate_date_for_instant(now))
        resolved = [self._resolve(reference, catalog, adding=adding) for reference in references]
        table = WatchedPlayer.__table__
        results = []
        with self._engine.begin() as connection:
            # One writer per user at a time, so the limit holds under concurrent adds.
            connection.execute(
                select(User.__table__.c.firebase_uid)
                .where(User.__table__.c.firebase_uid == firebase_uid)
                .with_for_update()
            )
            watched = {row.player_id: row.name for row in self._watched(connection, firebase_uid)}
            for reference, found in zip(references, resolved, strict=True):
                status, player = found.status, found.player
                if status is None and adding:
                    if player["player_id"] in watched:
                        status = "already_watched"
                    elif len(watched) >= WATCHLIST_LIMIT:
                        status = "limit_reached"
                    else:
                        connection.execute(
                            table.insert().values(
                                firebase_uid=firebase_uid,
                                player_id=player["player_id"],
                                name=player["name"],
                                added_at=now,
                            )
                        )
                        watched[player["player_id"]] = player["name"]
                        status = "added"
                elif status is None:
                    if player["player_id"] in watched:
                        connection.execute(
                            delete(table).where(
                                table.c.firebase_uid == firebase_uid,
                                table.c.player_id == player["player_id"],
                            )
                        )
                        if player["name"] is None:
                            player = {**player, "name": watched[player["player_id"]]}
                        del watched[player["player_id"]]
                        status = "removed"
                    elif player["name"] is None:
                        status, player = "not_found", None
                    else:
                        status = "not_watched"
                result: dict[str, Any] = {"input": reference, "status": status, "player": player}
                if status == "ambiguous":
                    result["candidates"] = list(found.candidates)
                results.append(result)
            rows = self._watched(connection, firebase_uid)
        teams = {
            athlete.player_id: athlete.team_abbreviation
            for athlete in map(CanonicalAthlete.from_row, catalog)
        }
        return {"results": results, **self._listing(rows, teams)}

    @staticmethod
    def _resolve(reference: int | str, catalog: Sequence[Mapping[str, Any]], *, adding: bool) -> _Resolved:
        wanted = str(reference).strip()
        if wanted.isdigit():
            matches = [CanonicalAthlete.from_row(row) for row in catalog if str(row["player_id"]) == wanted]
            if not matches and not adding:
                # Removal by id works for a player who has left the catalog.
                return _Resolved(None, {"player_id": int(wanted), "name": None, "team": None})
        else:
            matches = list(catalog_athlete_matches(catalog, wanted))
        if not matches:
            return _Resolved("not_found", None)
        if len(matches) > 1:
            ordered = sorted(matches, key=lambda athlete: athlete.player_id)
            return _Resolved("ambiguous", None, tuple(map(_athlete_json, ordered)))
        return _Resolved(None, _athlete_json(matches[0]))

    @staticmethod
    def _watched(connection: Connection, firebase_uid: str) -> list[Any]:
        table = WatchedPlayer.__table__
        return connection.execute(
            select(table.c.player_id, table.c.name, table.c.added_at)
            .where(table.c.firebase_uid == firebase_uid)
            .order_by(table.c.added_at, table.c.player_id)
        ).all()

    @staticmethod
    def _listing(rows: Iterable[Any], teams: Mapping[int, str | None]) -> dict[str, Any]:
        return {
            "players": [
                {
                    "player_id": row.player_id,
                    "name": row.name,
                    "team": teams.get(row.player_id),
                    "added_at": _iso_z(row.added_at),
                }
                for row in rows
            ],
            "limit": WATCHLIST_LIMIT,
        }

    def _season(self, on_date: date) -> str:
        return schedule_season(self._settings, self._event_catalog, on_date)

    def _catalog(self, on_date: date) -> list[Mapping[str, Any]]:
        if self._athlete_catalog is None:
            raise ProviderUnavailableError("The Athlete Catalog is not available. Please try again later.")
        return list(self._athlete_catalog.get_catalog(self._season(on_date), active_only=False))

    def _teams(self, on_date: date) -> dict[int, str | None]:
        return {
            athlete.player_id: athlete.team_abbreviation
            for athlete in map(CanonicalAthlete.from_row, self._catalog(on_date))
        }

    # -- changes ---------------------------------------------------------------

    def changes(self, firebase_uid: str, body: Any) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise InvalidInputError(
                "The changes body must be a JSON object.", public_details={"parameters": []}
            )
        now = assume_utc(self._clock())
        slate_date = _parse_date(body.get("date"), now)
        token = body.get("from_check")
        if token is not None:
            window = self._stored_window(firebase_uid, token, body, slate_date, now)
            answer, _pulled = self._answer(window)
            return {**answer, "check": token, "recorded": False}
        requested = _parse_since(body.get("since"))
        if requested is not None and requested > now:
            _bad("since")

        with self._engine.connect() as connection:
            watched = tuple(row.player_id for row in self._watched(connection, firebase_uid))
            check = connection.execute(
                select(ChangesCheck.__table__).where(ChangesCheck.__table__.c.firebase_uid == firebase_uid)
            ).one_or_none()
        if requested is not None:
            since, since_from = requested, "request"
        elif check is not None:
            since, since_from = assume_utc(check.checked_at), "last_check"
        else:
            since, since_from = now - DEFAULT_LOOKBACK, "default"
        clamped = since < now - MAX_LOOKBACK
        since = max(since, now - MAX_LOOKBACK)
        # The previous check's end is this one's start, unless clamped to 48 hours.
        continues = since_from == "last_check" and not clamped and check is not None
        remembered = _remembered_pulls(check, now)
        answer, window = self._answer(
            _Window(
                date=slate_date,
                since=since,
                since_from=since_from,
                checked_at=now,
                watched=watched,
                baseline=check.injury_source_id if continues else None,
                newest=None,
                lines_from=check.quote_id if continues else None,
                lines_to=None,
                seen_pulls=remembered if since_from == "last_check" else {},
                pulled=None,
            )
        )
        token = secrets.token_urlsafe(12)
        self._record_check(
            firebase_uid,
            now,
            window.newest or (check.injury_source_id if check is not None else None) or _NO_REPORT,
            # The earliest check to see a pull keeps its time.
            {key: remembered.get(key, _iso_z(now)) for key in window.pulled} | remembered,
            token,
            window,
        )
        return {**answer, "check": token, "recorded": True}

    def _stored_window(
        self, firebase_uid: str, token: Any, body: Mapping[str, Any], slate_date: date, now: datetime
    ) -> _Window:
        """The caller's own window under ``token``, kept ``WINDOW_KEPT``."""

        if body.get("since") is not None:
            _bad("since", "from_check")
        table = ChangesWindow.__table__
        row = None
        if isinstance(token, str):
            with self._engine.connect() as connection:
                row = connection.execute(
                    select(table.c.created_at, table.c.window).where(
                        table.c.token == token, table.c.firebase_uid == firebase_uid
                    )
                ).one_or_none()
        if row is None or assume_utc(row.created_at) < now - WINDOW_KEPT:
            _bad("from_check")
        window = _Window.from_json(row.window)
        if body.get("date") is not None and slate_date != window.date:
            _bad("date", "from_check")
        return window

    def _answer(self, window: _Window) -> tuple[dict[str, Any], _Window]:
        """What changed in ``window``, and the window with its injury reports and pulled lines resolved."""

        if self._event_catalog is None:
            raise ProviderUnavailableError("The NBA schedule is not available. Please try again later.")
        season = self._season(window.date)
        events = slate_events(self._event_catalog, self._settings, window.date, season)
        catalog = self._catalog(window.date)
        athletes = {athlete.player_id: athlete for athlete in map(CanonicalAthlete.from_row, catalog)}

        sources = (
            []
            if self._injury_sources is None
            else self._injury_sources.sources_seen_since(INJURY_SOURCE, window.since - _REPORT_SEEN_SLACK)
        )
        if window.newest is not None:
            sources = [(source_id, entries) for source_id, entries in sources if source_id <= window.newest]
        names = AthleteNameIndex(catalog)
        reports = [_report(source_id, entries, events, names, athletes) for source_id, entries in sources]
        injuries, baseline = _status_changes(reports, window.since, window.baseline)

        game_of_team = {
            team: str(event["nba_game_id"]) for event in events for team in _event_tricodes(event)
        }
        watched_games = {
            player_id: (team, game_of_team[team])
            for player_id in window.watched
            for team in (
                canonical_nba_team_abbreviation(getattr(athletes.get(player_id), "team_abbreviation", None)),
            )
            if team in game_of_team
        }
        # One snapshot, so the lines posted now match the history up to its newest row.
        with request_read_scope(self._engine, repeatable_read=True) as (connection, _session):
            line_items, pulled, lines_to = _line_changes(
                connection,
                {game for _team, game in watched_games.values()},
                set(watched_games),
                window.since,
                window.lines_from,
                window.lines_to,
                skip=window.seen_pulls,
                pulled_at_end=window.pulled,
            )

        players = []
        for player_id in window.watched:
            if player_id not in watched_games:
                continue
            team, game_id = watched_games[player_id]
            own = [item for item in injuries if item["player_id"] == player_id and item["game_id"] == game_id]
            teammates = sorted(
                (
                    item
                    for item in injuries
                    if item["game_id"] == game_id and item["team"] == team and item["player_id"] != player_id
                ),
                key=lambda item: (item["team"], item["name"]),
            )
            lines = line_items.get(player_id, [])
            if own or teammates or lines:
                players.append(
                    {
                        "player_id": player_id,
                        "name": athletes[player_id].display_name,
                        "team": team,
                        "game_id": game_id,
                        "injury": own[0] if own else None,
                        "teammates": teammates,
                        "lines": lines,
                    }
                )
        order = {str(event["nba_game_id"]): index for index, event in enumerate(events)}
        everyone = (
            []
            if window.watched
            else sorted(injuries, key=lambda item: (order[item["game_id"]], item["team"], item["name"]))
        )
        answer = {
            "date": window.date.isoformat(),
            "since": _iso_z(window.since),
            "since_from": window.since_from,
            "checked_at": _iso_z(window.checked_at),
            "watchlist_size": len(window.watched),
            "changed": bool(players or everyone),
            "players": players,
            "injuries": everyone,
        }
        resolved = replace(
            window,
            baseline=baseline,
            newest=max((source_id for source_id, _entries in sources), default=_NO_REPORT),
            lines_to=lines_to,
            pulled=frozenset(pulled),
        )
        return answer, resolved

    def _record_check(
        self,
        firebase_uid: str,
        now: datetime,
        source_id: int | None,
        pulled: Mapping[str, str],
        token: str,
        window: _Window,
    ) -> None:
        table = ChangesCheck.__table__
        windows = ChangesWindow.__table__
        values = {
            "checked_at": now,
            "injury_source_id": source_id,
            "pulled_lines": json.dumps(sorted(pulled.items()), separators=(",", ":")),
            "quote_id": window.lines_to,
        }
        with self._engine.begin() as connection:
            dialect_insert = postgresql_insert if connection.dialect.name == "postgresql" else sqlite_insert
            statement = dialect_insert(table).values(firebase_uid=firebase_uid, **values)
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=[table.c.firebase_uid],
                    set_={name: statement.excluded[name] for name in values},
                    # A slower call that started earlier never moves the cursor back.
                    where=table.c.checked_at < statement.excluded.checked_at,
                )
            )
            connection.execute(
                delete(windows).where(
                    windows.c.firebase_uid == firebase_uid, windows.c.created_at < now - WINDOW_KEPT
                )
            )
            connection.execute(
                windows.insert().values(
                    token=token, firebase_uid=firebase_uid, created_at=now, window=window.to_json()
                )
            )


# -- injury reports ----------------------------------------------------------------


def _event_tricodes(event: Mapping[str, Any]) -> tuple[str, str]:
    return (
        canonical_nba_team_abbreviation(event["away_team"]["tricode"]),
        canonical_nba_team_abbreviation(event["home_team"]["tricode"]),
    )


def _report_moment(report_time: str) -> datetime | None:
    try:
        return assume_utc(datetime.fromisoformat(report_time))
    except ValueError:
        return None


def _report(
    source_id: int,
    entries: Sequence[Mapping[str, Any]],
    events: Sequence[Mapping[str, Any]],
    names: AthleteNameIndex,
    athletes: Mapping[int, CanonicalAthlete],
) -> _Report:
    """One stored report's rows for the date's games, keyed by game, team and player."""

    games = {}
    for event in events:
        away, home = _event_tricodes(event)
        game_date = slate_date_for_instant(parse_utc_iso(str(event["scheduled_at"]))).isoformat()
        games[(game_date, f"{away}@{home}")] = (str(event["nba_game_id"]), {away, home})
    rows: dict[tuple[str, str, int | str], _Listed] = {}
    for entry in entries:
        away, _, home = str(entry.get("matchup") or "").partition("@")
        matchup = f"{canonical_nba_team_abbreviation(away)}@{canonical_nba_team_abbreviation(home)}"
        game = games.get((str(entry.get("game_date") or ""), matchup))
        team = canonical_nba_team_abbreviation(entry.get("source_team_tricode"))
        if game is None or team not in game[1]:
            continue
        printed = str(entry.get("source_player_name") or "")
        player_id = names.resolve(printed, team)
        athlete = None if player_id is None else athletes.get(int(player_id))
        listed = _Listed(
            player_id=None if player_id is None else int(player_id),
            name=printed if athlete is None else athlete.display_name,
            team=team,
            game_id=game[0],
            status=report_status(entry),
            reason=str(entry.get("reason") or ""),
        )
        rows[(game[0], team, listed.player_id if listed.player_id is not None else printed)] = listed
    report_time = max((str(entry.get("report_time") or "") for entry in entries), default="")
    return _Report(source_id, report_time, _report_moment(report_time) if report_time else None, rows)


def _status_changes(
    reports: Sequence[_Report], since: datetime, stored_baseline: int | None
) -> tuple[list[dict[str, Any]], int]:
    """Each status that differs between the report in force at ``since`` and the newest report, and that
    baseline's source (``_NO_REPORT`` for none)."""

    ids = [report.source_id for report in reports]
    if stored_baseline == _NO_REPORT:
        start = None
    elif stored_baseline in ids:
        start = ids.index(stored_baseline)
    else:
        start = max(
            (
                index
                for index, report in enumerate(reports)
                if report.moment is None or report.moment <= since
            ),
            default=None,
        )
    baseline = {} if start is None else reports[start].rows
    later = reports if start is None else reports[start + 1 :]
    current = dict(baseline)
    changed_on: dict[Any, _Report] = {}
    for report in later:
        for key in current.keys() | report.rows.keys():
            before, after = current.get(key), report.rows.get(key)
            if (before and before.status) != (after and after.status):
                changed_on[key] = report
        current = dict(report.rows)
    items = []
    for key in baseline.keys() | current.keys():
        old, new = baseline.get(key), current.get(key)
        if (old and old.status) == (new and new.status):
            continue
        listed = new or old
        items.append(
            {
                "player_id": listed.player_id,
                "name": listed.name,
                "team": listed.team,
                "game_id": listed.game_id,
                "old_status": None if old is None else old.status,
                "new_status": None if new is None else new.status,
                "reason": old.reason if new is None else changed_on[key].rows[key].reason,
                "report_time": changed_on[key].report_time,
            }
        )
    return items, _NO_REPORT if start is None else reports[start].source_id


# -- lines ----------------------------------------------------------------------------


def _remembered_pulls(check: Any, now: datetime) -> dict[str, str]:
    """When a check first saw each pulled line, keyed by cell and last value time, still in memory."""

    if check is None:
        return {}
    cutoff = _iso_z(now - _PULLED_MEMORY)
    return {key: pulled_at for key, pulled_at in json.loads(check.pulled_lines) if pulled_at >= cutoff}


def _cell_key(cell: Cell, seen_at: str) -> str:
    game_id, player_id, market, book = cell
    return f"{book}|{game_id}|{player_id}|{market}|{seen_at}"


def _runs(sightings: Sequence[_Sighting], pulls: Sequence[datetime]) -> list[_Sighting]:
    """Each value with the time it was first stored.

    Equal neighbours merge unless a check saw the line pulled between them: the
    later row is then a re-post, a new run.
    """

    runs: list[_Sighting] = []
    previous: datetime | None = None
    for sighting in sightings:
        reposted = previous is not None and any(previous <= pull < sighting.at for pull in pulls)
        if not runs or runs[-1].value != sighting.value or reposted:
            runs.append(sighting)
        previous = sighting.at
    return runs


def _value(run: _Sighting) -> dict[str, Any]:
    line, over, under = run.value
    return {"line": line, "over": over, "under": under, "seen_at": _iso_z(run.at)}


def _line_changes(
    connection: Connection,
    game_ids: set[str],
    player_ids: set[int],
    since: datetime,
    lines_from: int | None,
    lines_to: int | None,
    *,
    skip: Mapping[str, str],
    pulled_at_end: frozenset[str] | None,
) -> tuple[dict[int, list[dict[str, Any]]], set[str], int]:
    """Each watched player's posted, moved and pulled sportsbook lines between the start and the end,
    every cell pulled at the end, and the end's quote row.

    The start is quote row ``lines_from`` (the last one the previous check read), else ``since`` by
    observed time; the end is quote row ``lines_to``, else the newest stored.  Writers commit quote
    rows in id order (``sportsbook_quotes``), so a row bound is exactly what was stored then.
    ``skip`` maps each pulled cell the previous check saw to when a check first saw it pulled.
    ``pulled_at_end`` is the cells an earlier read of this window found pulled; ``None`` reads what the
    books post now.
    """

    quote = SportsbookPropQuote.__table__
    latest = SportsbookPropLatest.__table__
    if lines_to is None:
        lines_to = connection.execute(select(func.max(quote.c.quote_id))).scalar() or 0
    if not game_ids or not player_ids:
        return {}, set(), lines_to
    books = sorted(SPORTSBOOK_BOOKS)
    history = connection.execute(
        select(
            quote.c.canonical_game_id,
            quote.c.canonical_player_id,
            quote.c.market_category,
            quote.c.book,
            quote.c.line,
            quote.c.over_price,
            quote.c.under_price,
            quote.c.observed_at,
            quote.c.quote_id,
        )
        .where(
            quote.c.canonical_game_id.in_(sorted(game_ids)),
            quote.c.canonical_player_id.in_(sorted(player_ids)),
            quote.c.book.in_(books),
            quote.c.quote_id <= lines_to,
        )
        .order_by(quote.c.observed_at, quote.c.quote_id)
    ).all()
    posted = (
        set()
        if pulled_at_end is not None
        else {
            (
                str(row.canonical_game_id),
                int(row.canonical_player_id),
                str(row.market_category),
                str(row.book),
            )
            for row in connection.execute(
                select(
                    latest.c.canonical_game_id,
                    latest.c.canonical_player_id,
                    latest.c.market_category,
                    latest.c.book,
                ).where(
                    latest.c.canonical_game_id.in_(sorted(game_ids)),
                    latest.c.canonical_player_id.in_(sorted(player_ids)),
                    latest.c.book.in_(books),
                )
            )
        }
    )
    cells: dict[Cell, list[_Sighting]] = {}
    for row in history:
        cell = (
            str(row.canonical_game_id),
            int(row.canonical_player_id),
            str(row.market_category),
            str(row.book),
        )
        cells.setdefault(cell, []).append(
            _Sighting(
                assume_utc(row.observed_at),
                (float(row.line), row.over_price, row.under_price),
                int(row.quote_id),
            )
        )
    items: dict[int, list[dict[str, Any]]] = {}
    pulled_seen: set[str] = set()
    kinds = {"posted": 0, "moved": 1, "pulled": 2}

    def stored_by_start(run: _Sighting) -> bool:
        return run.at <= since if lines_from is None else run.quote_id <= lines_from

    for cell, sightings in cells.items():
        prefix = _cell_key(cell, "")
        runs = _runs(sightings, [parse_utc_iso(at) for key, at in skip.items() if key.startswith(prefix)])
        at_since = next((run for run in reversed(runs) if stored_by_start(run)), None)
        if at_since is not None and _cell_key(cell, _iso_z(at_since.at)) in skip:
            # A check already saw that value pulled, and nothing was stored until ``since``.
            at_since = None
        changed_after = not all(map(stored_by_start, runs))
        last = runs[-1]
        key = _cell_key(cell, _iso_z(last.at))
        posted_now = cell in posted if pulled_at_end is None else key not in pulled_at_end
        if posted_now:
            if at_since is None and changed_after:
                kind, old, new = "posted", None, _value(last)
            elif at_since is not None and at_since.value[0] != last.value[0]:
                kind, old, new = "moved", _value(at_since), _value(last)
            else:
                continue
        else:
            pulled_seen.add(key)
            if key in skip:
                continue
            kind, old, new = "pulled", _value(last), None
        game_id, player_id, market, book = cell
        items.setdefault(player_id, []).append(
            {"kind": kind, "game_id": game_id, "market": market, "book": book, "old": old, "new": new}
        )
    for entries in items.values():
        entries.sort(key=lambda item: (item["market"], item["book"], kinds[item["kind"]]))
    return items, pulled_seen, lines_to


__all__ = ["WATCHLIST_LIMIT", "WatchlistService", "player_references"]
