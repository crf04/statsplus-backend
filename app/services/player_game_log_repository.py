"""Transactional persistence and deterministic reads for player game logs."""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Any

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError

from app.domain.freshness import (
    exact_age_seconds,
    exact_seconds,
    exact_timedelta,
    within_max_age,
)
from app.domain.nba_events import (
    REGULAR_SEASON_TYPE,
    validate_player_game_log_season_type,
)
from app.domain.pbp_metrics import PBP_GAME_FIELDS
from app.domain.utc import assume_utc
from app.errors import raise_if_query_timeout
from app.models.collection_control import (
    PublicationPointer,
    PublicationPointerHistory,
    PublicationStream,
    PublicationVersion,
)
from app.models.player_game_log import (
    PlayerGameLog,
    PlayerGameLogRefresh,
    PlayerGameLogSync,
    PublicationPlayerGameLog,
)
from app.services.database_first_activation import (
    PublicationPayloadError,
    PublicationRead,
    decode_player_game_logs,
)
from app.services.nba_stats_adapter import validate_canonical_season
from app.services.player_game_log_projection import (
    decode_player_game_log_projection,
)
from app.services.player_game_log_values import (
    player_game_log_market_values,
    validate_player_game_log_components,
)
from app.services.request_reads import read_connection
from app.services.statistic_catalog import StatisticCatalog
from app.services.stats_freshness_repository import (
    PLAYER_GAME_LOG_SURFACE,
    StatsFreshnessRepository,
)


@dataclass(frozen=True, slots=True)
class PlayerGameLogRecord:
    season: str
    season_type: str
    player_id: int
    game_id: str
    player_name: str
    game_date: date
    team_id: int
    team_tricode: str
    opponent_team_id: int
    opponent_team_tricode: str
    is_home: bool
    minutes: float
    points: int
    rebounds: int
    assists: int
    field_goals_made: int
    field_goals_attempted: int
    three_pointers_made: int
    three_pointers_attempted: int
    free_throws_made: int = 0
    free_throws_attempted: int = 0
    offensive_rebounds: int = 0
    defensive_rebounds: int = 0
    turnovers: int = 0
    steals: int = 0
    blocks: int = 0
    personal_fouls: int = 0
    #: PBPStats' per-game Usage, 0-100.  Carried by the ledger publication
    #: only; the legacy table has no such column and an older publication
    #: omits it.
    usage_pct: float | None = None
    pbp_shot_quality: float | None = None
    pbp_ast_points: int | None = None
    pbp_unassisted_fgm: int | None = None
    pbp_shooting_fouls_drawn: int | None = None
    pbp_putback_pts: int | None = None
    pbp_second_chance_pts: int | None = None
    pbp_self_oreb: int | None = None
    pbp_live_tov: int | None = None
    pbp_dead_tov: int | None = None
    pbp_bad_pass_tov: int | None = None
    pbp_lost_ball_tov: int | None = None
    pbp_2pt_fouls_drawn: int | None = None
    pbp_3pt_fouls_drawn: int | None = None
    pbp_and_one_trips: int | None = None
    pbp_penalty_pts: int | None = None
    pbp_bad_pass_stl: int | None = None
    pbp_lost_ball_stl: int | None = None
    pbp_recovered_blk: int | None = None
    pbp_avg_2pt_distance: float | None = None
    pbp_avg_3pt_distance: float | None = None


PUBLICATION_ONLY = ("usage_pct", *PBP_GAME_FIELDS)


def legacy_row(record: PlayerGameLogRecord) -> dict[str, Any]:
    """The columns of the legacy ``player_game_logs`` table for one record."""

    row = asdict(record)
    for key in PUBLICATION_ONLY:
        del row[key]
    return row


@dataclass(frozen=True, slots=True)
class PlayerGameLogFreshness:
    season: str
    source_provider: str | None
    retrieved_at: datetime | None
    row_count: int
    source_row_count: int
    identity_source_row_count: int
    #: Nothing is treated as a complete publication without PBP-derived,
    #: parity-checked evidence; the safe default for any legacy/NBA-derived or
    #: unknown state is ``in_progress``.
    publication_status: str = "in_progress"


@dataclass(frozen=True, slots=True)
class PlayerGameLogReadFreshness:
    status: str
    retrieved_at: datetime | None


@dataclass(frozen=True, slots=True)
class PlayerGameLogPublication:
    row_count: int
    recovered_removed_row_count: int


@dataclass(frozen=True, slots=True)
class PlayerGameLogRefreshChange:
    """One game staged for atomic publication by a refresh run."""

    game_id: str
    season_type: str
    records: tuple[PlayerGameLogRecord, ...]
    checksum: str


@dataclass(frozen=True, slots=True)
class PlayerGameLogSyncStatus:
    season: str
    game_id: str
    season_type: str
    status: str
    checksum: str
    row_count: int
    source_provider: str
    retrieved_at: datetime


@dataclass(frozen=True, slots=True)
class PlayerSeasonRate:
    season: str
    player_id: int
    game_count: int
    total_minutes: float
    per_game: dict[str, float]
    per_minute: dict[str, float]


@dataclass(frozen=True, slots=True)
class PlayerSeasonLogSummary:
    season: str
    player_id: int
    season_rate: PlayerSeasonRate | None
    last_ten_minutes: tuple[float, ...]
    # The same filtered evidence used by season_rate, retained for full box totals.
    rate_rows: tuple[PlayerGameLogRecord, ...] = ()


def _by_player(records: Iterable[PlayerGameLogRecord]) -> dict[int, tuple[PlayerGameLogRecord, ...]]:
    grouped: dict[int, list[PlayerGameLogRecord]] = {}
    for record in records:
        grouped.setdefault(record.player_id, []).append(record)
    return {player_id: tuple(rows) for player_id, rows in grouped.items()}


class PlayerGameLogRepository:
    """Publish season facts and observe one explicit current stats surface."""

    #: A Publication's projected rows never change once composed, so decoded
    #: season rows are cached under the publication and season that produced them and
    #: bounded to the latest few generations -- an older one's rows are worth
    #: nothing once a newer one activates.
    _SUMMARY_PROJECTION_CACHE_PUBLICATIONS = 2

    #: A composed ``PlayerSeasonLogSummary`` is also pure evidence of the one
    #: immutable publication generation it was read from, along with the rate
    #: season type and focal-game exclusion the caller asked for.  Cached
    #: summaries are keyed by all four parts and bounded to the latest few
    #: generations, so a warm Target read skips both the projection decode
    #: and the season-rate arithmetic for every player it has seen.
    _SEASON_SUMMARY_CACHE_GENERATIONS = 2

    def __init__(
        self,
        engine: Engine,
        *,
        statistic_catalog: StatisticCatalog,
        stats_surface_max_age: timedelta,
        stats_surface_season: str,
        clock: Callable[[], datetime] | None = None,
        write_fence: Any | None = None,
        serve_stale: bool = False,
        publication_reader: Any | None = None,
    ) -> None:
        self.engine = engine
        self._stats_surface_season = validate_canonical_season(stats_surface_season)
        self._surface_freshness = StatsFreshnessRepository(engine, surface=PLAYER_GAME_LOG_SURFACE)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._write_fence = write_fence
        self._serve_stale = bool(serve_stale)
        self._publication_reader = publication_reader
        # publication_id -> {player_id: decoded season rows}, oldest first.
        self._summary_projection_cache: OrderedDict[
            tuple[str, str], dict[int, tuple[PlayerGameLogRecord, ...]]
        ] = OrderedDict()
        self._summary_projection_cache_lock = threading.Lock()
        # generation -> {(player_id, season, rate_season_type,
        # exclude_game_id): PlayerSeasonLogSummary}, oldest first.
        self._season_summary_cache: OrderedDict[
            Any, dict[tuple[int, str, str | None, str | None], PlayerSeasonLogSummary]
        ] = OrderedDict()
        self._season_summary_cache_lock = threading.Lock()
        self._stats_surface_max_age_seconds = exact_seconds(
            exact_timedelta(
                exact_seconds(stats_surface_max_age),
                field="PLAYER_GAME_LOG_MAX_AGE_HOURS",
            )
        )
        self._market_statistics = tuple(
            statistic for statistic in statistic_catalog.statistics if statistic.market_category is not None
        )
        required_components = {
            component for statistic in self._market_statistics for component in statistic.components
        }
        stored_components = set(PlayerGameLogRecord.__dataclass_fields__)
        validate_player_game_log_components(required_components, stored_components=stored_components)

    def publish(
        self,
        season: str,
        records: Iterable[PlayerGameLogRecord],
        *,
        retrieved_at: datetime,
        source_provider: str,
        source_row_count: int,
        identity_source_row_count: int | None = None,
        allow_empty: bool = False,
        publication_status: str = "in_progress",
        current_catalog_game_ids: frozenset[str] | None = None,
        recoverable_game_ids: frozenset[str] = frozenset(),
    ) -> PlayerGameLogPublication:
        canonical_season = validate_canonical_season(season)
        if publication_status not in {"complete", "in_progress"}:
            raise ValueError("publication_status must be complete or in_progress")
        if not source_provider or source_provider != source_provider.strip():
            raise ValueError("source_provider must be a non-empty canonical value")
        if (
            isinstance(source_row_count, bool)
            or not isinstance(source_row_count, int)
            or source_row_count < 0
        ):
            raise ValueError("source_row_count must be a non-negative integer")
        if identity_source_row_count is None:
            identity_source_row_count = source_row_count
        if (
            isinstance(identity_source_row_count, bool)
            or not isinstance(identity_source_row_count, int)
            or identity_source_row_count < 0
            or identity_source_row_count > source_row_count
        ):
            raise ValueError("identity_source_row_count must be between zero and source_row_count")

        unique: dict[tuple[int, str], PlayerGameLogRecord] = {}
        canonical_input_count = 0
        for record in records:
            canonical_input_count += 1
            if record.season != canonical_season:
                raise ValueError("every player game log must belong to the publication season")
            validate_player_game_log_season_type(record.season_type)
            key = (record.player_id, record.game_id)
            existing = unique.get(key)
            # The service rejects provider conflicts for telemetry; publish repeats
            # the invariant because it is also a direct persistence boundary.
            if existing is not None and existing != record:
                raise ValueError("conflicting player game log facts share one identity")
            unique[key] = record

        if not unique and not allow_empty:
            raise ValueError("empty player game log snapshot cannot be published")
        if source_row_count < canonical_input_count:
            raise ValueError("source_row_count cannot be smaller than canonical input rows")
        if identity_source_row_count < canonical_input_count:
            raise ValueError("identity_source_row_count cannot be smaller than canonical input rows")

        retrieved = assume_utc(retrieved_at)
        log_table = PlayerGameLog.__table__
        refresh_table = PlayerGameLogRefresh.__table__
        with self.engine.begin() as connection:
            self._assert_legacy_write_allowed(connection=connection)
            existing_row_count = connection.execute(
                select(refresh_table.c.row_count).where(refresh_table.c.season == canonical_season)
            ).scalar_one_or_none()
            if not unique and existing_row_count is not None and existing_row_count > 0:
                raise ValueError("empty player game log snapshot cannot replace a valid publication")
            published_keys = set(
                connection.execute(
                    select(log_table.c.player_id, log_table.c.game_id).where(
                        log_table.c.season == canonical_season
                    )
                ).all()
            )
            removed_keys = published_keys.difference(unique)
            if removed_keys:
                if current_catalog_game_ids is None:
                    raise ValueError("a player game log publication cannot remove cumulative facts")
                if any(
                    game_id in current_catalog_game_ids and game_id not in recoverable_game_ids
                    for _player_id, game_id in removed_keys
                ):
                    raise ValueError("a player game log publication cannot remove eligible cumulative facts")
            connection.execute(delete(log_table).where(log_table.c.season == canonical_season))
            if unique:
                connection.execute(insert(log_table), [legacy_row(record) for record in unique.values()])
            values = {
                "source_provider": source_provider,
                "retrieved_at": retrieved,
                "row_count": len(unique),
                "source_row_count": source_row_count,
                "identity_source_row_count": identity_source_row_count,
                "publication_status": publication_status,
            }
            result = connection.execute(
                update(refresh_table).where(refresh_table.c.season == canonical_season).values(**values)
            )
            if result.rowcount == 0:
                connection.execute(insert(refresh_table).values(season=canonical_season, **values))
            if canonical_season == self._stats_surface_season:
                self._surface_freshness.record_success(retrieved, connection=connection)
        return PlayerGameLogPublication(
            row_count=len(unique),
            recovered_removed_row_count=len(removed_keys),
        )

    def list_player_rows(
        self,
        season: str,
        player_id: int,
        *,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        canonical_season = validate_canonical_season(season)
        if publication_snapshot is not None:
            read = publication_snapshot.read("player_game_logs")
            if getattr(read, "projection_ready", False):
                return self._projected_player_rows(
                    read.publication_id,
                    canonical_season,
                    player_id,
                    connection=connection,
                )
        publication_rows = self._publication_rows(canonical_season, publication_snapshot=publication_snapshot)
        if publication_rows is not None:
            return tuple(record for record in publication_rows if record.player_id == player_id)
        if not self._season_is_readable(canonical_season):
            return ()
        log_table = PlayerGameLog.__table__
        with self.engine.connect() as connection:
            rows = connection.execute(
                self._published_rows_statement()
                .where(
                    log_table.c.season == canonical_season,
                    log_table.c.player_id == player_id,
                )
                .order_by(log_table.c.game_date.desc(), log_table.c.game_id.desc())
            ).mappings()
            return tuple(PlayerGameLogRecord(**dict(row)) for row in rows)

    def list_players_rows(
        self,
        season: str,
        player_ids: Iterable[int],
        *,
        publication_snapshot: Any | None = None,
    ) -> dict[int, tuple[PlayerGameLogRecord, ...] | None]:
        """Every stored row of several players in one season, one query.

        Each player's rows are those ``list_player_rows`` returns (every team
        he played for, every season type).  A player with no rows is absent.
        A player whose projected rows are corrupt maps to ``None``: unreadable
        is not empty, and one corrupt player never spoils the others.
        """

        canonical_season = validate_canonical_season(season)
        canonical_ids = tuple(sorted(set(player_ids)))
        if not canonical_ids:
            return {}
        if publication_snapshot is not None:
            read = publication_snapshot.read("player_game_logs")
            if getattr(read, "projection_ready", False):
                if read.publication_id is None:
                    return {}
                projection = PublicationPlayerGameLog.__table__
                with read_connection(self.engine, None) as connection:
                    found = connection.execute(
                        select(projection.c.player_id, projection.c.row_payload)
                        .where(
                            projection.c.publication_id == read.publication_id,
                            projection.c.player_id.in_(canonical_ids),
                        )
                        .order_by(
                            projection.c.game_date.desc(),
                            projection.c.game_id.desc(),
                        )
                    ).all()
                payloads: dict[int, list[Any]] = {}
                for player_id, payload in found:
                    payloads.setdefault(player_id, []).append(payload)
                grouped: dict[int, tuple[PlayerGameLogRecord, ...] | None] = {}
                for player_id, player_payloads in payloads.items():
                    try:
                        grouped[player_id] = tuple(
                            decode_player_game_log_projection(player_payloads, season=canonical_season)
                        )
                    except PublicationPayloadError:
                        grouped[player_id] = None
                return grouped
        publication_rows = self._publication_rows(canonical_season, publication_snapshot=publication_snapshot)
        if publication_rows is not None:
            return _by_player(record for record in publication_rows if record.player_id in canonical_ids)
        if not self._season_is_readable(canonical_season):
            return {}
        log_table = PlayerGameLog.__table__
        with self.engine.connect() as connection:
            rows = connection.execute(
                self._published_rows_statement()
                .where(
                    log_table.c.season == canonical_season,
                    log_table.c.player_id.in_(canonical_ids),
                )
                .order_by(log_table.c.game_date.desc(), log_table.c.game_id.desc())
            ).mappings()
            return _by_player(PlayerGameLogRecord(**dict(row)) for row in rows)

    def _projected_player_rows(
        self,
        publication_id: str | None,
        season: str,
        player_id: int,
        *,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        """Read only one player's immutable rows from the active projection."""

        if publication_id is None:
            return ()
        projection = PublicationPlayerGameLog.__table__
        return self._decode_projection(
            select(projection.c.row_payload)
            .where(
                projection.c.publication_id == publication_id,
                projection.c.player_id == player_id,
            )
            .order_by(
                projection.c.game_date.desc(),
                projection.c.game_id.desc(),
            ),
            season=season,
            connection=connection,
        )

    def list_game_rows(
        self,
        season: str,
        game_id: str,
        *,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        """Return every canonical row stored for one exact game."""

        canonical_season = validate_canonical_season(season)
        if publication_snapshot is not None:
            read = publication_snapshot.read("player_game_logs")
            if getattr(read, "projection_ready", False):
                return self._projected_game_rows(
                    read.publication_id,
                    canonical_season,
                    game_id,
                    connection=connection,
                )
        publication_rows = self._publication_rows(canonical_season, publication_snapshot=publication_snapshot)
        if publication_rows is not None:
            return tuple(
                sorted(
                    (record for record in publication_rows if record.game_id == game_id),
                    key=lambda record: record.player_id,
                )
            )
        if not self._season_is_readable(canonical_season, connection=connection):
            return ()
        log_table = PlayerGameLog.__table__
        with read_connection(self.engine, connection) as connection:
            rows = connection.execute(
                self._published_rows_statement()
                .where(
                    log_table.c.season == canonical_season,
                    log_table.c.game_id == game_id,
                )
                .order_by(log_table.c.player_id.asc())
            ).mappings()
            return tuple(PlayerGameLogRecord(**dict(row)) for row in rows)

    def retained_game_rows(
        self,
        season: str,
        game_id: str,
        *,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...] | None:
        """One game's rows from the season's retained activation, or ``None``.

        The retained activation is the latest unrevoked, unretired pointer-history
        row for the season.  A candidate that never activated has no row, and a
        publication a rollback withdrew is revoked, so neither can be read.
        ``None`` means no retained authority exists (or its projection is
        absent), and the caller keeps the game unavailable.
        """

        retained = self.retained_game_read(season, game_id, connection=connection)
        return None if retained is None else retained[0]

    def retained_game_read(
        self,
        season: str,
        game_id: str,
        *,
        connection: Connection | None = None,
    ) -> tuple[tuple[PlayerGameLogRecord, ...], PublicationRead | None] | None:
        """``retained_game_rows`` and the Publication read they came from.

        The read describes the retained publication in the snapshot read
        shape, its freshness from the publication reader's per-stream rule;
        it is ``None`` without a reader to apply that rule.
        """

        canonical_season = validate_canonical_season(season)
        with read_connection(self.engine, connection) as connection:
            retained = self._retained_authority(canonical_season, connection)
            if retained is None:
                return None
            publication_id, fence = retained
            rows = self._projected_game_rows(
                publication_id,
                canonical_season,
                game_id,
                connection=connection,
            )
            return rows, self._retained_read(publication_id, fence, connection=connection)

    def retained_season_read(
        self, season: str, *, connection: Connection | None = None
    ) -> tuple[str, int, PublicationRead | None] | None:
        """``(publication_id, fence, read)`` a past season's retained read serves.

        Two small reads and no payload: the identity a cache of Matchups
        composed from that season's retained Publication keys on, and the read
        (``None`` without a publication reader) its provenance reports.
        ``None`` when the season retains nothing.
        """

        canonical_season = validate_canonical_season(season)
        with read_connection(self.engine, connection) as connection:
            retained = self._retained_authority(canonical_season, connection)
            if retained is None:
                return None
            publication_id, fence = retained
            return (
                publication_id,
                fence,
                self._retained_read(publication_id, fence, connection=connection),
            )

    def _retained_authority(self, season: str, connection: Connection) -> tuple[str, int] | None:
        """``(publication_id, fence)`` a past season's retained read serves.

        The latest unrevoked, unretired pointer-history row whose version still
        exists; ``None`` when there is none or its projection is absent.
        """

        history = PublicationPointerHistory.__table__
        projection = PublicationPlayerGameLog.__table__
        versions = PublicationVersion.__table__
        retained = connection.execute(
            select(history.c.publication_id, history.c.fence)
            .where(
                history.c.stream_key == "player_game_logs",
                history.c.season == season,
                history.c.revoked_at.is_(None),
                history.c.retired_at.is_(None),
                # A pruned publication can never serve; it must not shadow
                # the season's latest version that still exists.
                select(versions.c.publication_id)
                .where(versions.c.publication_id == history.c.publication_id)
                .exists(),
            )
            .order_by(history.c.fence.desc())
            .limit(1)
        ).first()
        if retained is None:
            return None
        projected = connection.execute(
            select(projection.c.publication_id)
            .where(projection.c.publication_id == retained.publication_id)
            .limit(1)
        ).first()
        if projected is None:
            return None
        return retained.publication_id, int(retained.fence)

    def _retained_season_reads(self, season: str, connection: Connection) -> bool:
        """Whether a past season's explicit game-log read would succeed.

        ``GameService`` reads a past season through the publication reader's
        ``retained_snapshot``, so that decides (stream enabled, serving
        status, projection ready).  Without a reader the retained selection
        decides.
        """

        capture = getattr(self._publication_reader, "retained_snapshot", None)
        if not callable(capture):
            return self._retained_authority(season, connection) is not None
        read = capture(
            ("player_game_logs",),
            season=season,
            projection_only_keys=frozenset({"player_game_logs"}),
        ).read("player_game_logs")
        return bool(read.available)

    def published_seasons(self) -> tuple[str, ...]:
        """Seasons a game-log read can succeed for, newest first.

        The season the active pointer names is judged by the publication
        reader's own snapshot (stream enabled, serving status, projection
        ready); every other season by the retained read's own selection
        (``_retained_authority``).  A season is listed only when its read
        would succeed, so a revoked, retired, pruned or projection-less
        publication, or a candidate that never activated, is not.
        """

        history = PublicationPointerHistory.__table__
        versions = PublicationVersion.__table__
        pointers = PublicationPointer.__table__
        with self.engine.connect() as connection:
            candidates = set(
                connection.execute(
                    select(history.c.season)
                    .where(
                        history.c.stream_key == "player_game_logs",
                        history.c.revoked_at.is_(None),
                        history.c.retired_at.is_(None),
                    )
                    .distinct()
                ).scalars()
            )
            active_season = connection.execute(
                select(versions.c.season)
                .join(
                    pointers,
                    pointers.c.active_publication_id == versions.c.publication_id,
                )
                .where(pointers.c.stream_key == "player_game_logs")
            ).scalar_one_or_none()
            if active_season is not None:
                candidates.add(active_season)
            listed = set()
            for candidate in candidates:
                try:
                    season = validate_canonical_season(candidate)
                except ValueError:
                    continue
                if candidate == active_season:
                    snapshot = self.read_publication_snapshot(season)
                    if snapshot is not None:
                        if snapshot.read("player_game_logs").available:
                            listed.add(season)
                        continue
                if self._retained_season_reads(season, connection):
                    listed.add(season)
        return tuple(sorted(listed, reverse=True))

    def _retained_read(
        self, publication_id: str, fence: int, *, connection: Connection
    ) -> PublicationRead | None:
        age_freshness = getattr(self._publication_reader, "age_freshness", None)
        if age_freshness is None:
            return None
        versions = PublicationVersion.__table__
        streams = PublicationStream.__table__
        publication = connection.execute(
            select(
                versions.c.season,
                versions.c.cutoff,
                versions.c.version,
                versions.c.status,
                versions.c.checksum,
                versions.c.created_at,
                versions.c.manifest_id,
                versions.c.event_catalog_publication_id,
                versions.c.event_catalog_checksum,
                streams.c.freshness_rule,
            )
            .join(streams, streams.c.stream_key == versions.c.stream_key)
            .where(versions.c.publication_id == publication_id)
        ).one()
        retrieved_at = assume_utc(publication.created_at)
        freshness, age = age_freshness(publication.freshness_rule, retrieved_at)
        return PublicationRead(
            stream_key="player_game_logs",
            publication_id=publication_id,
            season=publication.season,
            cutoff=assume_utc(publication.cutoff).isoformat(),
            version=int(publication.version),
            # The retained version's own status; no pointer names it now.
            status=publication.status,
            freshness=freshness,
            age_seconds=age,
            payload=None,
            retrieved_at=retrieved_at,
            checksum=publication.checksum,
            fence=fence,
            manifest_id=publication.manifest_id,
            event_catalog_publication_id=publication.event_catalog_publication_id,
            event_catalog_checksum=publication.event_catalog_checksum,
            projection_ready=True,
        )

    def _projected_game_rows(
        self,
        publication_id: str | None,
        season: str,
        game_id: str,
        *,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        if publication_id is None:
            return ()
        projection = PublicationPlayerGameLog.__table__
        return self._decode_projection(
            select(projection.c.row_payload)
            .where(
                projection.c.publication_id == publication_id,
                projection.c.game_id == game_id,
            )
            .order_by(projection.c.player_id.asc()),
            season=season,
            connection=connection,
        )

    def _projected_opponent_rows(
        self,
        publication_id: str | None,
        season: str,
        *,
        player_ids: tuple[int, ...] | None,
        opponent_team_id: int,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        """Read one opponent's rows from the projection.

        The where clause leads with the opponent index's columns, so a card
        never scans the publication's other opponents.  ``player_ids`` of
        ``None`` narrows to the opponent alone.
        """

        if publication_id is None:
            return ()
        projection = PublicationPlayerGameLog.__table__
        conditions = [
            projection.c.publication_id == publication_id,
            projection.c.opponent_team_id == opponent_team_id,
        ]
        if player_ids is not None:
            conditions.append(projection.c.player_id.in_(player_ids))
        return self._decode_projection(
            select(projection.c.row_payload)
            .where(*conditions)
            .order_by(
                projection.c.game_date.desc(),
                projection.c.player_id.asc(),
                projection.c.game_id.desc(),
            ),
            season=season,
            connection=connection,
        )

    def _projected_summary_rows(
        self,
        season: str,
        player_ids: tuple[int, ...],
        *,
        publication_snapshot: Any | None,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...] | None:
        """Read one player pool's season rows from the active projection.

        ``None`` means this snapshot carries no projection, so the caller keeps
        its existing payload or legacy path.
        """

        if publication_snapshot is None:
            return None
        read = publication_snapshot.read("player_game_logs")
        if not getattr(read, "projection_ready", False):
            return None
        if read.publication_id is None:
            return ()
        return self._cached_summary_rows(read.publication_id, season, player_ids, connection=connection)

    def _cached_summary_rows(
        self,
        publication_id: str,
        season: str,
        player_ids: tuple[int, ...],
        *,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        """Decode each player's season rows once per immutable publication.

        A Target backtest asks this question once per saved Target, each
        naming a different opponent's player pool against the same active
        publication.  Without this cache, every one of those requests
        re-selects and re-JSON-decodes up to a season's worth of rows for
        every player it names, even the players an earlier request in the
        same generation already decoded.  Publications are immutable once
        composed, so a cached player's rows never go stale; only the number
        of publications kept live is bounded.
        """

        # Rows decode per season, so a read naming another season than the
        # publication's (a rollover race) must never fill this one's entry.
        key = (publication_id, season)
        with self._summary_projection_cache_lock:
            cache = self._summary_projection_cache.get(key)
            if cache is None:
                cache = {}
                self._summary_projection_cache[key] = cache
            self._summary_projection_cache.move_to_end(key)
            missing = tuple(player_id for player_id in player_ids if player_id not in cache)

        if missing:
            projection = PublicationPlayerGameLog.__table__
            decoded = self._decode_projection(
                select(projection.c.row_payload)
                .where(
                    projection.c.publication_id == publication_id,
                    projection.c.player_id.in_(missing),
                )
                .order_by(
                    projection.c.player_id.asc(),
                    projection.c.game_date.asc(),
                    projection.c.game_id.asc(),
                ),
                season=season,
                connection=connection,
            )
            by_player: dict[int, list[PlayerGameLogRecord]] = {player_id: [] for player_id in missing}
            for record in decoded:
                by_player[record.player_id].append(record)
            for player_id in missing:
                cache.setdefault(player_id, tuple(by_player[player_id]))
            with self._summary_projection_cache_lock:
                while len(self._summary_projection_cache) > self._SUMMARY_PROJECTION_CACHE_PUBLICATIONS:
                    self._summary_projection_cache.popitem(last=False)

        return tuple(record for player_id in player_ids for record in cache.get(player_id, ()))

    def _cached_season_summaries(
        self,
        generation: Any,
        exchange: tuple[str, str | None, str | None],
        player_ids: tuple[int, ...],
    ) -> dict[int, PlayerSeasonLogSummary]:
        """Return the already-composed summaries one generation can reuse."""

        with self._season_summary_cache_lock:
            cache = self._season_summary_cache.get(generation)
            if cache is None:
                # An unseen generation is not inserted here: a lookup that
                # fills nothing must not take a residency slot, or a failed
                # compute could leave an unbounded number resident.
                return {}
            self._season_summary_cache.move_to_end(generation)
            return {
                player_id: cache[(player_id, *exchange)]
                for player_id in player_ids
                if (player_id, *exchange) in cache
            }

    def _store_season_summaries(
        self,
        generation: Any,
        exchange: tuple[str, str | None, str | None],
        summaries: Mapping[int, PlayerSeasonLogSummary],
    ) -> None:
        """Cache each composed summary under its generation, then evict old."""

        if not summaries:
            return
        with self._season_summary_cache_lock:
            cache = self._season_summary_cache.get(generation)
            if cache is None:
                # The generation may have been evicted while this computation
                # ran; its keys carry the season and caller shape, so a stale
                # entry can never be mis-keyed under a live generation.
                cache = {}
            self._season_summary_cache[generation] = cache
            self._season_summary_cache.move_to_end(generation)
            for player_id, summary in summaries.items():
                cache[(player_id, *exchange)] = summary
            while len(self._season_summary_cache) > self._SEASON_SUMMARY_CACHE_GENERATIONS:
                self._season_summary_cache.popitem(last=False)

    def _decode_projection(
        self, statement, *, season: str, connection: Connection | None = None
    ) -> tuple[PlayerGameLogRecord, ...]:
        with read_connection(self.engine, connection) as connection:
            payloads = connection.execute(statement).scalars().all()
        try:
            return tuple(decode_player_game_log_projection(payloads, season=season))
        except PublicationPayloadError:
            # A corrupt immutable projection fails closed and never falls back
            # to a different legacy generation.
            return ()

    def get_freshness(self, season: str, *, connection: Connection | None = None) -> PlayerGameLogFreshness:
        canonical_season = validate_canonical_season(season)
        refresh_table = PlayerGameLogRefresh.__table__
        with read_connection(self.engine, connection) as connection:
            row = (
                connection.execute(select(refresh_table).where(refresh_table.c.season == canonical_season))
                .mappings()
                .one_or_none()
            )
        if row is None:
            return PlayerGameLogFreshness(canonical_season, None, None, 0, 0, 0)
        return PlayerGameLogFreshness(
            season=canonical_season,
            source_provider=row["source_provider"],
            retrieved_at=assume_utc(row["retrieved_at"]),
            row_count=int(row["row_count"]),
            source_row_count=int(row["source_row_count"]),
            identity_source_row_count=int(row["identity_source_row_count"]),
            publication_status=str(row["publication_status"]),
        )

    def get_read_freshness(
        self,
        season: str,
        *,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> PlayerGameLogReadFreshness:
        canonical_season = validate_canonical_season(season)
        if self._publication_reader is not None:
            if publication_snapshot is not None:
                read = publication_snapshot.read("player_game_logs")
            else:
                read = self._publication_reader.read("player_game_logs", season=canonical_season)
            if not read.legacy_fallback_allowed:
                return PlayerGameLogReadFreshness(
                    read.freshness if read.available else read.status,
                    read.retrieved_at,
                )
        publication = self.get_freshness(canonical_season, connection=connection)
        if publication.retrieved_at is None:
            return PlayerGameLogReadFreshness("missing", None)
        if canonical_season != self._stats_surface_season:
            return PlayerGameLogReadFreshness("fresh", publication.retrieved_at)
        completed_at = self._surface_freshness.get(connection=connection).last_successful_completion
        if completed_at is None:
            return PlayerGameLogReadFreshness("missing", publication.retrieved_at)
        elapsed = exact_seconds(assume_utc(self._clock()) - completed_at)
        age = exact_age_seconds(max(elapsed, Decimal(0)), field="player game log publication age")
        status = "fresh" if within_max_age(age, self._stats_surface_max_age_seconds) else "stale"
        return PlayerGameLogReadFreshness(status, publication.retrieved_at)

    def publish_refresh(
        self,
        season: str,
        changes: Iterable[PlayerGameLogRefreshChange],
        *,
        retrieved_at: datetime,
        source_provider: str,
        expected_complete_game_ids: frozenset[str],
    ) -> PlayerGameLogPublication:
        """Atomically publish one refresh run's staged game facts.

        The refresh service collects and fully validates every target game
        before calling this method, so a single transaction replaces the
        changed games' player rows, upserts their per-game sync evidence,
        recomputes the season sidecar, and advances the configured current
        season's stats-surface observation.  A run that fails before this
        boundary changes nothing, preserving the exact prior fact rows and the
        last complete publication.
        """
        canonical_season = validate_canonical_season(season)
        if not source_provider or source_provider != source_provider.strip():
            raise ValueError("source_provider must be a non-empty canonical value")
        staged: dict[str, tuple[str, tuple[PlayerGameLogRecord, ...], str]] = {}
        for change in changes:
            if not change.game_id or change.game_id != change.game_id.strip():
                raise ValueError("game_id must be a non-empty canonical value")
            if not change.checksum or change.checksum != change.checksum.strip():
                raise ValueError("checksum must be a non-empty canonical value")
            validate_player_game_log_season_type(change.season_type)
            unique: dict[tuple[int, str], PlayerGameLogRecord] = {}
            for record in change.records:
                if record.season != canonical_season or record.game_id != change.game_id:
                    raise ValueError("every player game log must belong to its game publication")
                if record.season_type != change.season_type:
                    raise ValueError("every player game log must match the game's phase")
                key = (record.player_id, record.game_id)
                existing = unique.get(key)
                if existing is not None and existing != record:
                    raise ValueError("conflicting player game log facts share one identity")
                unique[key] = record
            if not unique:
                raise ValueError("a completed game must publish at least one player fact")
            staged[change.game_id] = (
                change.season_type,
                tuple(unique.values()),
                change.checksum,
            )

        retrieved = assume_utc(retrieved_at)
        log_table = PlayerGameLog.__table__
        refresh_table = PlayerGameLogRefresh.__table__
        sync_table = PlayerGameLogSync.__table__
        published_rows = 0
        with self.engine.begin() as connection:
            self._assert_legacy_write_allowed(connection=connection)
            for game_id, (season_type, records, checksum) in staged.items():
                connection.execute(
                    delete(log_table).where(
                        log_table.c.season == canonical_season,
                        log_table.c.game_id == game_id,
                    )
                )
                connection.execute(
                    insert(log_table),
                    [legacy_row(record) for record in records],
                )
                sync_values = {
                    "season": canonical_season,
                    "game_id": game_id,
                    "season_type": season_type,
                    "status": "complete",
                    "checksum": checksum,
                    "row_count": len(records),
                    "source_provider": source_provider,
                    "retrieved_at": retrieved,
                }
                result = connection.execute(
                    update(sync_table)
                    .where(
                        sync_table.c.season == canonical_season,
                        sync_table.c.game_id == game_id,
                    )
                    .values(**sync_values)
                )
                if result.rowcount == 0:
                    connection.execute(insert(sync_table).values(**sync_values))
                published_rows += len(records)
            row_count = connection.execute(
                select(func.count()).select_from(log_table).where(log_table.c.season == canonical_season)
            ).scalar_one()
            publication_status = self._completed_coverage_status(
                connection,
                canonical_season,
                expected_complete_game_ids,
            )
            values = {
                "source_provider": source_provider,
                "retrieved_at": retrieved,
                "row_count": int(row_count),
                "source_row_count": int(row_count),
                "identity_source_row_count": int(row_count),
                "publication_status": publication_status,
            }
            result = connection.execute(
                update(refresh_table).where(refresh_table.c.season == canonical_season).values(**values)
            )
            if result.rowcount == 0:
                connection.execute(insert(refresh_table).values(season=canonical_season, **values))
            if canonical_season == self._stats_surface_season:
                self._surface_freshness.record_success(retrieved, connection=connection)
        return PlayerGameLogPublication(
            row_count=published_rows,
            recovered_removed_row_count=0,
        )

    def _assert_legacy_write_allowed(self, *, connection: Any | None = None) -> None:
        """Keep the pre-activation writer additive but fence it after cutover."""

        if self._write_fence is not None:
            checker = getattr(self._write_fence, "assert_writable", None)
            if callable(checker):
                checker("player_game_logs", connection=connection)

    def _publication_rows(
        self, season: str, *, publication_snapshot: Any | None = None
    ) -> tuple[PlayerGameLogRecord, ...] | None:
        """Read immutable facts; only an explicitly inactive stream falls back."""

        if self._publication_reader is None:
            return None
        read = (
            publication_snapshot.read("player_game_logs")
            if publication_snapshot is not None
            else self._publication_reader.read("player_game_logs", season=season)
        )
        if read.legacy_fallback_allowed:
            return None
        if not read.available:
            return ()
        try:
            if read.decoded is not None:
                return tuple(read.decoded)
            return tuple(decode_player_game_logs(read.payload, season=season))
        except PublicationPayloadError:
            # The route remains degraded rather than serving a different
            # generation of legacy facts when an active immutable document is
            # malformed.
            return ()

    def _completed_coverage_status(
        self,
        connection: Any,
        season: str,
        expected_complete_game_ids: frozenset[str],
    ) -> str:
        if not expected_complete_game_ids:
            return "complete"
        sync_table = PlayerGameLogSync.__table__
        stored = set(
            connection.execute(
                select(sync_table.c.game_id).where(
                    sync_table.c.season == season,
                    sync_table.c.status == "complete",
                )
            )
            .scalars()
            .all()
        )
        return "complete" if expected_complete_game_ids.issubset(stored) else "in_progress"

    def has_complete_publication(self, season: str) -> bool:
        """Whether this season may serve database-first reads.

        A season is durably complete only when its sidecar carries a complete
        publication and that publication is still valid: a historical season
        with any sidecar is complete, while the configured current season must
        also carry a fresh stats-surface observation.  A database that does not
        own the player-log surface (such as the read-only demo fixture) simply
        reports no complete publication.
        """
        canonical_season = validate_canonical_season(season)
        try:
            if self._publication_reader is not None:
                publication = self._publication_reader.read("player_game_logs", season=canonical_season)
                if not publication.legacy_fallback_allowed:
                    return bool(publication.available)
            freshness = self.get_freshness(canonical_season)
            if freshness.retrieved_at is None or freshness.publication_status != "complete":
                return False
            if self._serve_stale:
                # Once database-first activation is enabled, a failed refresh
                # never hides the last good complete publication.  The caller
                # receives its real stale status separately.
                return True
            return self.get_read_freshness(canonical_season).status == "fresh"
        except SQLAlchemyError as error:
            raise_if_query_timeout(error)
            return False

    def read_publication_snapshot(self, season: str) -> Any | None:
        """Read the player-log publication once for one request.

        The stored game-log source uses this snapshot for both its completeness
        decision and row projection. Readers without the snapshot seam retain
        the legacy completeness path.
        """

        canonical_season = validate_canonical_season(season)
        if self._publication_reader is None:
            return None
        projected_snapshot = getattr(
            self._publication_reader,
            "snapshot_player_game_logs",
            None,
        )
        if callable(projected_snapshot):
            try:
                return projected_snapshot(season=canonical_season)
            except SQLAlchemyError as error:
                raise_if_query_timeout(error)
                return None
        snapshot = getattr(self._publication_reader, "snapshot", None)
        if not callable(snapshot):
            snapshot = getattr(self._publication_reader, "read_snapshot", None)
        if not callable(snapshot):
            return None
        try:
            return snapshot(("player_game_logs",), season=canonical_season)
        except SQLAlchemyError as error:
            raise_if_query_timeout(error)
            return None

    def stored_game_ids(self, season: str) -> frozenset[str]:
        """Return the governed game identities with stored facts for a season."""
        canonical_season = validate_canonical_season(season)
        log_table = PlayerGameLog.__table__
        with self.engine.connect() as connection:
            rows = (
                connection.execute(
                    select(log_table.c.game_id).where(log_table.c.season == canonical_season).distinct()
                )
                .scalars()
                .all()
            )
        return frozenset(str(row) for row in rows)

    def get_sync_status(
        self,
        season: str,
        game_id: str,
        *,
        connection: Connection | None = None,
    ) -> PlayerGameLogSyncStatus | None:
        """Return the bounded synchronization evidence for one game."""
        canonical_season = validate_canonical_season(season)
        sync_table = PlayerGameLogSync.__table__
        with read_connection(self.engine, connection) as connection:
            row = (
                connection.execute(
                    select(sync_table).where(
                        sync_table.c.season == canonical_season,
                        sync_table.c.game_id == game_id,
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        return PlayerGameLogSyncStatus(
            season=canonical_season,
            game_id=str(row["game_id"]),
            season_type=str(row["season_type"]),
            status=str(row["status"]),
            checksum=str(row["checksum"]),
            row_count=int(row["row_count"]),
            source_provider=str(row["source_provider"]),
            retrieved_at=assume_utc(row["retrieved_at"]),
        )

    @staticmethod
    def game_checksum(records: Iterable[PlayerGameLogRecord]) -> str:
        """Return one bounded checksum over a game's normalized facts."""
        facts = [
            (
                record.game_id,
                record.player_id,
                record.player_name,
                str(record.game_date),
                record.team_id,
                record.opponent_team_id,
                record.is_home,
                record.minutes,
                record.points,
                record.rebounds,
                record.assists,
                record.field_goals_made,
                record.field_goals_attempted,
                record.three_pointers_made,
                record.three_pointers_attempted,
                record.free_throws_made,
                record.free_throws_attempted,
                record.offensive_rebounds,
                record.defensive_rebounds,
                record.turnovers,
                record.steals,
                record.blocks,
                record.personal_fouls,
            )
            for record in records
        ]
        digest = sha256()
        for fact in sorted(facts):
            digest.update(repr(fact).encode("utf-8"))
        return digest.hexdigest()

    def get_season_rate(
        self,
        season: str,
        player_id: int,
        *,
        season_type: str | None = REGULAR_SEASON_TYPE,
        exclude_game_id: str | None = None,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> PlayerSeasonRate | None:
        return self.get_player_summaries(
            season,
            (player_id,),
            rate_season_type=season_type,
            exclude_game_id=exclude_game_id,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )[player_id].season_rate

    def get_player_summaries(
        self,
        season: str,
        player_ids: Iterable[int],
        *,
        rate_season_type: str | None = REGULAR_SEASON_TYPE,
        exclude_game_id: str | None = None,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> dict[int, PlayerSeasonLogSummary]:
        """Return per-player rates and chronological combined-phase last tens.

        ``exclude_game_id`` drops one focal game from every summary so a
        historical participant's own result never feeds its own baseline.
        """

        canonical_season = validate_canonical_season(season)
        canonical_ids = tuple(sorted(set(player_ids)))
        if not canonical_ids:
            return {}
        if rate_season_type is not None:
            rate_season_type = validate_player_game_log_season_type(rate_season_type)
        cached_summaries: dict[int, PlayerSeasonLogSummary] = {}
        compute_ids = canonical_ids
        if publication_snapshot is not None:
            generation = getattr(publication_snapshot, "generation", publication_snapshot)
            cached_summaries = self._cached_season_summaries(
                generation,
                (canonical_season, rate_season_type, exclude_game_id),
                canonical_ids,
            )
            compute_ids = tuple(player_id for player_id in canonical_ids if player_id not in cached_summaries)
            if not compute_ids:
                return cached_summaries
        rows_by_player: dict[int, list[PlayerGameLogRecord]] = {player_id: [] for player_id in compute_ids}
        projected_rows = self._projected_summary_rows(
            canonical_season,
            compute_ids,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )
        publication_rows = (
            self._publication_rows(canonical_season, publication_snapshot=publication_snapshot)
            if projected_rows is None
            else None
        )
        if projected_rows is not None:
            for record in projected_rows:
                rows_by_player[record.player_id].append(record)
        elif publication_rows is not None:
            for record in publication_rows:
                if record.player_id in rows_by_player:
                    rows_by_player[record.player_id].append(record)
        elif self._season_is_readable(canonical_season, connection=connection):
            log_table = PlayerGameLog.__table__
            with read_connection(self.engine, connection) as connection:
                rows = connection.execute(
                    self._published_rows_statement()
                    .where(
                        log_table.c.season == canonical_season,
                        log_table.c.player_id.in_(compute_ids),
                    )
                    .order_by(
                        log_table.c.player_id.asc(),
                        log_table.c.game_date.asc(),
                        log_table.c.game_id.asc(),
                    )
                ).mappings()
                for row in rows:
                    record = PlayerGameLogRecord(**dict(row))
                    rows_by_player[record.player_id].append(record)
        if exclude_game_id is not None:
            rows_by_player = {
                player_id: [row for row in rows if row.game_id != exclude_game_id]
                for player_id, rows in rows_by_player.items()
            }
        computed = {
            player_id: PlayerSeasonLogSummary(
                season=canonical_season,
                player_id=player_id,
                season_rate=self._season_rate(
                    canonical_season,
                    player_id,
                    tuple(
                        row
                        for row in rows_by_player[player_id]
                        if rate_season_type is None or row.season_type == rate_season_type
                    ),
                ),
                rate_rows=tuple(
                    row
                    for row in rows_by_player[player_id]
                    if rate_season_type is None or row.season_type == rate_season_type
                ),
                last_ten_minutes=tuple(row.minutes for row in rows_by_player[player_id][-10:]),
            )
            for player_id in compute_ids
        }
        summaries = {**cached_summaries, **computed}
        if publication_snapshot is not None:
            generation = getattr(publication_snapshot, "generation", publication_snapshot)
            self._store_season_summaries(
                generation,
                (canonical_season, rate_season_type, exclude_game_id),
                computed,
            )
        return summaries

    def _season_rate(
        self,
        season: str,
        player_id: int,
        rows: tuple[PlayerGameLogRecord, ...],
    ) -> PlayerSeasonRate | None:
        total_minutes = sum(row.minutes for row in rows)
        if not rows or total_minutes <= 0:
            return None
        row_values = tuple(self._market_values(row) for row in rows)
        totals = {
            statistic.market_category: sum(values[statistic.market_category] for values in row_values)
            for statistic in self._market_statistics
            if statistic.market_category is not None
        }
        return PlayerSeasonRate(
            season=season,
            player_id=player_id,
            game_count=len(rows),
            total_minutes=total_minutes,
            per_game={market: value / len(rows) for market, value in totals.items()},
            per_minute={market: value / total_minutes for market, value in totals.items()},
        )

    def get_last_ten_minutes(
        self,
        season: str,
        player_id: int,
        *,
        publication_snapshot: Any | None = None,
    ) -> tuple[float, ...]:
        return self.get_player_summaries(season, (player_id,), publication_snapshot=publication_snapshot)[
            player_id
        ].last_ten_minutes

    def list_h2h_rows(
        self,
        season: str,
        player_id: int,
        opponent_team_id: int,
        *,
        before_date: date | None = None,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        return self._list_rows(
            season,
            player_ids=(player_id,),
            opponent_team_id=opponent_team_id,
            before_date=before_date,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )

    def list_team_rows(self, season: str, team_id: int, *, publication_snapshot=None):
        """Read a team's game-time roster from the same immutable log rows."""
        season = validate_canonical_season(season)
        if publication_snapshot is not None:
            read = publication_snapshot.read("player_game_logs")
            if getattr(read, "projection_ready", False):
                if read.publication_id is None:
                    return ()
                table = PublicationPlayerGameLog.__table__
                games = select(table.c.game_id).where(
                    table.c.publication_id == read.publication_id,
                    table.c.opponent_team_id == team_id,
                )
                return self._decode_projection(
                    select(table.c.row_payload)
                    .where(
                        table.c.publication_id == read.publication_id,
                        table.c.game_id.in_(games),
                        table.c.opponent_team_id != team_id,
                    )
                    .order_by(table.c.game_date.desc(), table.c.game_id.desc()),
                    season=season,
                )
        published = self._publication_rows(season, publication_snapshot=publication_snapshot)
        if published is not None:
            return tuple(
                sorted(
                    (row for row in published if row.team_id == team_id),
                    key=lambda row: (row.game_date, row.game_id),
                    reverse=True,
                )
            )
        if not self._season_is_readable(season):
            return ()
        table = PlayerGameLog.__table__
        with self.engine.connect() as connection:
            rows = connection.execute(
                self._published_rows_statement()
                .where(
                    table.c.season == season,
                    table.c.team_id == team_id,
                )
                .order_by(table.c.game_date.desc(), table.c.game_id.desc())
            ).mappings()
            return tuple(PlayerGameLogRecord(**dict(row)) for row in rows)

    def list_team_player_ids(self, season: str, team_id: int, *, publication_snapshot=None) -> frozenset[int]:
        """The ids of the players ``list_team_rows`` returns rows for, without decoding a row.

        Ids are read from the indexed projection columns, so a corrupt row's
        player still counts; his own rows are judged where they are decoded.
        """
        season = validate_canonical_season(season)
        if publication_snapshot is not None:
            read = publication_snapshot.read("player_game_logs")
            if getattr(read, "projection_ready", False):
                if read.publication_id is None:
                    return frozenset()
                table = PublicationPlayerGameLog.__table__
                # Two reads, not one semi-join: a publication newer than the
                # table's statistics is estimated at one row, and Postgres then
                # nests the loop (about 4 s for a 2025-26 team in production).
                with read_connection(self.engine, None) as connection:
                    games = (
                        connection.execute(
                            select(table.c.game_id)
                            .where(
                                table.c.publication_id == read.publication_id,
                                table.c.opponent_team_id == team_id,
                            )
                            .distinct()
                        )
                        .scalars()
                        .all()
                    )
                    if not games:
                        return frozenset()
                    return frozenset(
                        connection.execute(
                            select(table.c.player_id)
                            .where(
                                table.c.publication_id == read.publication_id,
                                table.c.game_id.in_(games),
                                table.c.opponent_team_id != team_id,
                            )
                            .distinct()
                        ).scalars()
                    )
        return frozenset(
            row.player_id
            for row in self.list_team_rows(season, team_id, publication_snapshot=publication_snapshot)
        )

    def list_team_recent_rows(
        self,
        season: str,
        team_id: int,
        *,
        before_date: date,
        games: int,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        """A team's own rows in its ``games`` most recent games before ``before_date``, newest first.

        The projection reads only those games, so the cost stays flat as the
        season grows; every other source cuts ``list_team_rows``.
        """

        season = validate_canonical_season(season)
        if publication_snapshot is not None:
            read = publication_snapshot.read("player_game_logs")
            if getattr(read, "projection_ready", False):
                if read.publication_id is None:
                    return ()
                table = PublicationPlayerGameLog.__table__
                recent = (
                    select(table.c.game_id)
                    .where(
                        table.c.publication_id == read.publication_id,
                        table.c.opponent_team_id == team_id,
                        table.c.game_date < before_date,
                    )
                    .group_by(table.c.game_id, table.c.game_date)
                    .order_by(table.c.game_date.desc(), table.c.game_id.desc())
                    .limit(games)
                )
                return self._decode_projection(
                    select(table.c.row_payload)
                    .where(
                        table.c.publication_id == read.publication_id,
                        table.c.game_id.in_(recent),
                        table.c.opponent_team_id != team_id,
                    )
                    .order_by(table.c.game_date.desc(), table.c.game_id.desc(), table.c.player_id),
                    season=season,
                    connection=connection,
                )
        rows = tuple(
            row
            for row in self.list_team_rows(season, team_id, publication_snapshot=publication_snapshot)
            if row.game_date < before_date
        )
        kept = set(tuple(dict.fromkeys(row.game_id for row in rows))[:games])
        return tuple(row for row in rows if row.game_id in kept)

    def list_opponent_rows(
        self,
        season: str,
        opponent_team_id: int,
        *,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        """Return every stored row against one opponent, league-wide.

        The same read the head-to-head cards make with the player set left
        open: a Target backtest asks which players in the whole league have
        faced this team, and only the evidence itself can say.

        How much this costs is the caller's choice, exactly as it is for the
        per-player reads.  Given a projection-ready ``publication_snapshot``
        it is one indexed scan of the opponent's own rows; given a rendered
        payload or none, it falls back to decoding the season and filtering in
        Python, which for a league-wide question is the whole league.
        """

        return self._list_rows(
            season,
            player_ids=None,
            opponent_team_id=opponent_team_id,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )

    def list_archetype_rows(
        self,
        season: str,
        player_ids: Iterable[int],
        opponent_team_id: int,
        *,
        before_date: date | None = None,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        canonical_ids = tuple(sorted(set(player_ids)))
        if not canonical_ids:
            return ()
        return self._list_rows(
            season,
            player_ids=canonical_ids,
            opponent_team_id=opponent_team_id,
            before_date=before_date,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )

    def _list_rows(
        self,
        season: str,
        *,
        player_ids: tuple[int, ...] | None,
        opponent_team_id: int,
        before_date: date | None = None,
        publication_snapshot: Any | None = None,
        connection: Connection | None = None,
    ) -> tuple[PlayerGameLogRecord, ...]:
        canonical_season = validate_canonical_season(season)
        if publication_snapshot is not None:
            read = publication_snapshot.read("player_game_logs")
            if getattr(read, "projection_ready", False):
                return self._before(
                    self._projected_opponent_rows(
                        read.publication_id,
                        canonical_season,
                        player_ids=player_ids,
                        opponent_team_id=opponent_team_id,
                        connection=connection,
                    ),
                    before_date,
                )
        publication_rows = self._publication_rows(canonical_season, publication_snapshot=publication_snapshot)
        if publication_rows is not None:
            # A rendered payload carries its rows in composition order, so the
            # card's newest-first contract is imposed here exactly as the
            # indexed and legacy statements impose it.
            return self._before(
                tuple(
                    sorted(
                        (
                            record
                            for record in publication_rows
                            if record.opponent_team_id == opponent_team_id
                            and (player_ids is None or record.player_id in player_ids)
                        ),
                        key=lambda record: (
                            record.game_date,
                            -record.player_id,
                            record.game_id,
                        ),
                        reverse=True,
                    )
                ),
                before_date,
            )
        if not self._season_is_readable(canonical_season, connection=connection):
            return ()
        log_table = PlayerGameLog.__table__
        statement = self._published_rows_statement().where(
            log_table.c.season == canonical_season,
            log_table.c.opponent_team_id == opponent_team_id,
        )
        if player_ids is not None:
            statement = statement.where(log_table.c.player_id.in_(player_ids))
        if before_date is not None:
            statement = statement.where(log_table.c.game_date < before_date)
        with read_connection(self.engine, connection) as connection:
            rows = connection.execute(
                statement.order_by(
                    log_table.c.game_date.desc(),
                    log_table.c.player_id.asc(),
                    log_table.c.game_id.desc(),
                )
            ).mappings()
            return tuple(PlayerGameLogRecord(**dict(row)) for row in rows)

    @staticmethod
    def _before(
        records: tuple[PlayerGameLogRecord, ...], before_date: date | None
    ) -> tuple[PlayerGameLogRecord, ...]:
        """Keep only rows strictly before a focal game's date."""

        if before_date is None:
            return records
        return tuple(record for record in records if record.game_date < before_date)

    def _season_is_readable(self, season: str, *, connection: Connection | None = None) -> bool:
        if self._serve_stale:
            publication = self.get_freshness(season, connection=connection)
            return publication.retrieved_at is not None and publication.row_count > 0
        if season != self._stats_surface_season:
            return True
        completed_at = self._surface_freshness.get(connection=connection).last_successful_completion
        if completed_at is None:
            return False
        elapsed = exact_seconds(assume_utc(self._clock()) - completed_at)
        age = exact_age_seconds(max(elapsed, Decimal(0)), field="player game log publication age")
        return within_max_age(age, self._stats_surface_max_age_seconds)

    @staticmethod
    def _published_rows_statement():
        log_table = PlayerGameLog.__table__
        refresh_table = PlayerGameLogRefresh.__table__
        return (
            select(log_table)
            .join(
                refresh_table,
                refresh_table.c.season == log_table.c.season,
            )
            .where(refresh_table.c.row_count > 0)
        )

    def _market_values(self, record: PlayerGameLogRecord) -> dict[str, float]:
        return player_game_log_market_values(record, self._market_statistics)


__all__ = [
    "PlayerGameLogFreshness",
    "PlayerGameLogPublication",
    "PlayerGameLogReadFreshness",
    "PlayerGameLogRecord",
    "PlayerGameLogRefreshChange",
    "PlayerGameLogRepository",
    "PlayerGameLogSyncStatus",
    "PlayerSeasonLogSummary",
    "PlayerSeasonRate",
]
