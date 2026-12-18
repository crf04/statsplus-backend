"""Slate reads from the canonical event catalog, in the slate date's season."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from nba_api.stats.static import teams as nba_teams
from sqlalchemy.exc import SQLAlchemyError

from app.config.settings import RuntimeSettings, get_runtime_settings
from app.domain.freshness import (
    exact_age_seconds,
    exact_seconds,
    exact_timedelta,
    time_window_timedelta,
    within_max_age,
)
from app.domain.nba_events import (
    is_all_star_kind,
    is_final_event,
    is_ordinary_classification,
    is_postponed_event,
    is_preseason_kind,
    resolve_stored_event_classification,
    season_for_game_id,
)
from app.domain.utc import assume_utc, parse_utc_iso
from app.errors import (
    InvalidInputError,
    ProviderUnavailableError,
    ResourceNotFoundError,
    raise_if_query_timeout,
)
from app.services.injury_listing import InjuredPlayer
from app.services.matchup_injuries import MatchupInjuryResult
from app.services.player_pool import PlayerPool, PoolRosterReader, RosterPlayer
from app.services.research_season import (
    game_capture,
    refuse_evidence_after_game,
    schedule_season,
    season_context,
    selected_season,
)
from app.services.response_provenance import (
    UNAVAILABLE_SOURCE,
    least_fresh,
    provenance_block,
)
from app.services.serving_season import merge_trailing, snapshot_trailing
from app.services.slate_fallback import read_slate
from app.services.slate_neighbors import EventCounts, neighbouring_game_dates

EASTERN = ZoneInfo("America/New_York")

logger = logging.getLogger(__name__)


class StoredInjuryOverrideReader(Protocol):
    def get_stored_injuries_many(
        self,
        *,
        events: Sequence[Mapping[str, Any]],
        season: str,
        pool_players_by_game: Mapping[str, Sequence[RosterPlayer]],
    ) -> Mapping[str, MatchupInjuryResult]: ...


class InjuryCountReader(Protocol):
    def status_counts(
        self, events: Sequence[Mapping[str, Any]], season: str
    ) -> Mapping[str, Mapping[str, int] | None]: ...


class InjuredPlayerReader(Protocol):
    def injured_players(
        self, events: Sequence[Mapping[str, Any]], season: str
    ) -> Mapping[str, Mapping[str, Sequence[InjuredPlayer]] | None]: ...


class PostedPlayerReader(Protocol):
    def posted_player_counts(
        self, events: Sequence[Mapping[str, Any]], season: str
    ) -> Mapping[tuple[str, str], int]: ...


class SlateService:
    """Shape one ET Slate Date from persisted schedule facts."""

    def __init__(
        self,
        event_catalog: Any | None,
        *,
        settings: RuntimeSettings | None = None,
        clock: Callable[[], datetime] | None = None,
        schedule_max_age: timedelta | None = None,
        player_pool: PoolRosterReader | None = None,
        injuries: StoredInjuryOverrideReader | None = None,
        injury_counts: InjuryCountReader | None = None,
        injured_players: InjuredPlayerReader | None = None,
        posted_players: PostedPlayerReader | None = None,
        publication_reader: Any | None = None,
        matchup_snapshot: Callable[[Any], tuple[str, Any]] | None = None,
    ) -> None:
        self.event_catalog = event_catalog
        self.settings = settings or get_runtime_settings()
        self._clock = clock or (lambda: datetime.now(UTC))
        self.player_pool = player_pool
        self.injuries = injuries
        self.injury_counts = injury_counts
        self.injured_players = injured_players
        self.posted_players = posted_players
        # ``matchup_snapshot(reader)`` captures what the games' Matchups read,
        # whose trailing families the Slate lists; a ``season_scoped`` copy
        # reads them in its selection.
        self.publication_reader = publication_reader
        self.matchup_snapshot = matchup_snapshot
        field = "SLATE_SCHEDULE_MAX_AGE_HOURS"
        if schedule_max_age is None:
            self.schedule_max_age = time_window_timedelta(
                self.settings.catalog.slate_schedule_max_age_hours,
                unit_seconds=3600,
                field=field,
            )
        else:
            self.schedule_max_age = exact_timedelta(exact_seconds(schedule_max_age), field=field)
        self.schedule_max_age_seconds = exact_seconds(self.schedule_max_age)

    def get_slate(
        self,
        requested_date: str | None = None,
        *,
        fallback: str | None = None,
        season: str | None = None,
        neighbours: bool = True,
        player_pool: PoolRosterReader | None = None,
        team_columns: bool = False,
    ) -> dict[str, Any]:
        """One ET Slate Date; ``fallback`` is the shared previous-game-day rule.

        ``season`` reads the date from that season's schedule rather than the
        date's own (or the pinned) season: a game's preview card reads the
        season its game ID names.  ``neighbours=False`` leaves
        ``previous_game_date`` and ``next_game_date`` unread (``None``), for a
        caller that never shows them.  ``player_pool`` reads the pool in place
        of the service's own, for a caller that keeps that read.
        ``team_columns`` adds each team's ``posted_player_count`` and
        ``injured`` (the home ticker's), which the other callers never read.
        """

        return read_slate(
            lambda day: self._slate_for(
                day, season, neighbours=neighbours, player_pool=player_pool, team_columns=team_columns
            ),
            requested_date,
            fallback,
        )

    def _slate_for(
        self,
        requested_date: str | None,
        season: str | None = None,
        *,
        neighbours: bool = True,
        player_pool: PoolRosterReader | None = None,
        team_columns: bool = False,
    ) -> dict[str, Any]:
        slate_date = self._parse_slate_date(requested_date)
        if self.event_catalog is None:
            raise ProviderUnavailableError("The NBA schedule is not available. Please try again later.")
        counts = EventCounts(self.event_catalog)
        # The date's own season, so a past date reads its own schedule and an
        # offseason date before collection reads the previous one's (empty).
        season = season or schedule_season(self.settings, counts, slate_date)
        refuse_evidence_after_game(self.publication_reader, season)
        observed_at = assume_utc(self._clock())
        if counts.count_events(season) == 0:
            # Neither the date's season nor the one before was ever collected;
            # retrying cannot change that, so it is a definite answer.
            raise ResourceNotFoundError(
                f"No NBA schedule is stored for the {season} season.",
                public_details={"season": season},
            )
        freshness = self.event_catalog.get_freshness(season, now=observed_at)
        retrieved_at = freshness.get("last_success_at")

        local_start = datetime.combine(slate_date, datetime.min.time(), EASTERN)
        local_end = local_start + timedelta(days=1)
        events = self.event_catalog.get_events_between(
            season,
            local_start.astimezone(UTC),
            local_end.astimezone(UTC),
        )
        games = []
        selected_events = []
        for event in events:
            game_id = str(event.get("nba_game_id", ""))
            classification = resolve_stored_event_classification(
                game_id, str(event.get("classification") or "")
            )
            if is_all_star_kind(classification.kind):
                continue
            selected_events.append(event)
            games.append(
                self._game(
                    event,
                    classification=classification.display,
                    canonical_kind=classification.kind,
                )
            )
        # The public ordering contract does not depend on repository behavior.
        games.sort(key=lambda game: (game["scheduled_at"], game["game_id"]))

        # Listed players per status from the stored official report: ``null``
        # for a game with no stored report (or when the report is not enabled).
        if self.injury_counts is not None:
            counts_by_game = self.injury_counts.status_counts(selected_events, season)
            for game in games:
                game["injury_counts"] = counts_by_game.get(game["game_id"])
        if team_columns and games:
            self._add_team_columns(games, selected_events, season)

        pool_freshness = PlayerPool.unavailable_freshness()
        injury_freshness = UNAVAILABLE_SOURCE
        player_pool = self.player_pool if player_pool is None or self.player_pool is None else player_pool
        if player_pool is not None:
            pool = player_pool.get_pool_roster(season=season, game_ids={game["game_id"] for game in games})
            pool_freshness = dict(pool.freshness)
            removed_player_ids: set[int] = set()
            if self.injuries is not None:
                pool_players_by_game: dict[str, tuple[RosterPlayer, ...]] = {}
                for event in selected_events:
                    team_ids = {int(event[f"{side}_team"]["id"]) for side in ("away", "home")}
                    pool_players_by_game[str(event.get("nba_game_id", ""))] = tuple(
                        player for player in pool.players if player.team_id in team_ids
                    )
                results = self.injuries.get_stored_injuries_many(
                    events=selected_events,
                    season=season,
                    pool_players_by_game=pool_players_by_game,
                )
                for result in results.values():
                    removed_player_ids.update(result.out_player_ids)
                # Each game's override removes its own players; the counts
                # are only as fresh as the stalest of them.
                injury_freshness = least_fresh(result.block for result in results.values())
            targetable_counts = dict(pool.team_counts)
            for player in pool.players:
                if player.canonical_player_id in removed_player_ids:
                    targetable_counts[player.team_id] = max(
                        targetable_counts.get(player.team_id, 0) - 1,
                        0,
                    )
            for game in games:
                projection_state = pool.game_states.get(game["game_id"])
                if projection_state is not None:
                    game["projection_state"] = dict(projection_state)
                for side in ("away_team", "home_team"):
                    team = game[side]
                    team["targetable_player_count"] = targetable_counts.get(team["team_id"], 0)

        schedule_freshness = {
            "status": (
                self._schedule_freshness(retrieved_at, observed_at=observed_at) if retrieved_at else "missing"
            ),
            "retrieved_at": retrieved_at,
        }
        previous_game_date, next_game_date = (
            neighbouring_game_dates(self.settings, self.event_catalog, slate_date, counts=counts)
            if neighbours
            else (None, None)
        )
        selected = selected_season(self.publication_reader) is not None
        # An explicit selection is captured even with no games, so a season
        # that is not offered is refused rather than shown empty.
        evidence = (
            self.matchup_snapshot(self.publication_reader)[1]
            if self.matchup_snapshot is not None and (games or selected)
            else None
        )
        context = season_context(self.publication_reader, evidence, lambda: None)
        return {
            **({} if context is None else {"season_context": context}),
            "slate_date": slate_date.isoformat(),
            "previous_game_date": previous_game_date,
            "next_game_date": next_game_date,
            "freshness": {
                "schedule": schedule_freshness,
                "pool": pool_freshness,
            },
            "games": games,
            # A Slate reads no Publication; its sources are its own reads.
            "provenance": provenance_block(
                None,
                {
                    "schedule": schedule_freshness,
                    "pool": pool_freshness,
                    "injuries": injury_freshness,
                },
            ),
            # The families its games' Matchups read from their previous season,
            # each game's as of its own tip.
            "trailing": (
                merge_trailing(
                    snapshot_trailing(game_capture(self.publication_reader, evidence, tip))
                    for tip in sorted({game["scheduled_at"] for game in games})
                )
                if games and evidence is not None
                else []
            ),
        }

    def _add_team_columns(
        self, games: Sequence[dict[str, Any]], events: Sequence[Mapping[str, Any]], season: str
    ) -> None:
        """Each team's posted players and injured players.

        Counts are ``null`` when nobody on the Slate Date has a posted line (the
        board is not up yet), else a number, ``0`` included.  ``injured`` is
        ``null`` for a game with no stored report.

        Each column is optional: a database failure reading it leaves that
        column ``null`` and the Slate still answers.  A statement timeout stays
        the public 503.
        """

        def optional(column: str, read: Callable[[], Any]) -> Any:
            try:
                return read()
            except SQLAlchemyError as error:
                raise_if_query_timeout(error)
                logger.warning("slate %s unreadable season=%s: %s", column, season, error)
                return None

        posted = (
            None
            if self.posted_players is None
            else optional(
                "posted_player_count", lambda: self.posted_players.posted_player_counts(events, season)
            )
        )
        injured = (
            None
            if self.injured_players is None
            else optional("injured", lambda: self.injured_players.injured_players(events, season))
        ) or {}
        for game in games:
            by_team = injured.get(game["game_id"])
            for side in ("away_team", "home_team"):
                team = game[side]
                team["posted_player_count"] = (
                    posted.get((game["game_id"], team["tricode"]), 0) if posted else None
                )
                team["injured"] = (
                    None
                    if by_team is None
                    else [player.wire() for player in by_team.get(team["tricode"], ())]
                )

    def game_slate_date(self, game_id: str) -> str:
        """The ET Slate Date (``YYYY-MM-DD``) of one stored game.

        The game is looked up in the season its ID names, even while
        ``NBA_CURRENT_SEASON`` pins another; a game the catalog does not hold
        is ``resource_not_found``.
        """

        if self.event_catalog is None:
            raise ProviderUnavailableError("The NBA schedule is not available. Please try again later.")
        season = season_for_game_id(game_id)
        event = None if season is None else self.event_catalog.get_event(season, game_id)
        if event is None:
            raise ResourceNotFoundError("The requested game was not found.")
        return self._scheduled_at(event).astimezone(EASTERN).date().isoformat()

    def _parse_slate_date(self, value: str | None) -> date:
        if value is None:
            parsed = assume_utc(self._clock()).astimezone(EASTERN).date()
        else:
            try:
                parsed = datetime.strptime(value, "%Y-%m-%d").date()
            except (TypeError, ValueError) as error:
                raise InvalidInputError("The slate date must use YYYY-MM-DD.", detail=error) from error
            if parsed.isoformat() != value:
                raise InvalidInputError("The slate date must use YYYY-MM-DD.")

        return parsed

    @staticmethod
    def _scheduled_at(event: Mapping[str, Any]) -> datetime:
        value = str(event["scheduled_at"])
        return parse_utc_iso(value)

    def _schedule_freshness(self, retrieved_at: str, *, observed_at: datetime) -> str:
        retrieved = parse_utc_iso(retrieved_at)
        elapsed = max(observed_at - retrieved, timedelta(0))
        age = exact_age_seconds(exact_seconds(elapsed), field="schedule age")
        return "fresh" if within_max_age(age, self.schedule_max_age_seconds) else "stale"

    @classmethod
    def _game(
        cls,
        event: Mapping[str, Any],
        *,
        classification: str,
        canonical_kind: str,
    ) -> dict[str, Any]:
        game_id = str(event["nba_game_id"])
        preseason = is_preseason_kind(canonical_kind)
        unusual_classification = None if is_ordinary_classification(classification) else classification
        if is_postponed_event(event):
            state = "postponed"
        elif is_final_event(event):
            state = "final"
        else:
            state = "scheduled"

        return {
            "game_id": game_id,
            "away_team": cls._team(event["away_team"]),
            "home_team": cls._team(event["home_team"]),
            "scheduled_at": cls._scheduled_at(event).isoformat(),
            "status": {"state": state, "label": str(event["status_text"])},
            "classification": unusual_classification,
            "preseason": preseason,
        }

    @staticmethod
    def _team(team: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "team_id": int(team["id"]),
            "tricode": str(team["tricode"]),
            "name": SlateService.team_name(team),
            "targetable_player_count": 0,
        }

    @staticmethod
    def team_name(team: Mapping[str, Any]) -> str | None:
        """The stored team name (blank or "None" is missing), else the NBA's name for the team id, else null.

        A catalog row can carry a null name; it must never become ``"None"``.
        """

        name = team.get("name")
        if name is not None and str(name).strip() not in {"", "None"}:
            return str(name).strip()
        known = nba_teams.find_team_name_by_id(int(team["id"]))
        return known["full_name"] if known else None


__all__ = ["SlateService"]
