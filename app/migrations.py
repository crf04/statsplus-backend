"""Repeatable migrations for the application's own database schema.

The bundled NBA data is a public read-only fixture and is not managed by
these migrations.  Migrations only create or upgrade tables owned by the
application, starting with the ``users`` table.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime as PythonDateTime
from typing import Any, Final

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    insert,
    inspect,
    select,
    text,
)
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlalchemy.sql import func

logger = logging.getLogger(__name__)


MIGRATION_TABLE_NAME: Final[str] = "schema_migrations"
MIGRATION_ADVISORY_LOCK_ID: Final[int] = 0x5354415453504C55
#: Serializes after-commit index builds; never taken inside a transaction.
MIGRATION_INDEX_BUILD_LOCK_ID: Final[int] = 0x5354415453504C56


@dataclass(frozen=True, slots=True)
class Migration:
    """A single ordered schema migration."""

    version: int
    name: str
    upgrade: Callable[[Connection], None]
    #: Work that must not run inside the migration transaction (PostgreSQL
    #: ``CREATE INDEX CONCURRENTLY``).  It runs after that transaction commits,
    #: on every ``run_migrations`` once the version is applied, so it must be
    #: idempotent and converge after an interruption.
    after_commit: Callable[[Engine], None] | None = None


@dataclass(frozen=True, slots=True)
class MigrationResult:
    """The result of applying zero or more pending migrations."""

    applied: tuple[str, ...]
    current_version: int


_migration_metadata = MetaData()
_schema_migrations = Table(
    MIGRATION_TABLE_NAME,
    _migration_metadata,
    Column("version", Integer, primary_key=True),
    Column("name", String(255), nullable=False),
    Column("applied_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)


def _create_users_table(connection: Connection) -> None:
    """Create the application-owned ``users`` table."""
    from app.models.user import User

    User.__table__.create(connection, checkfirst=True)


def _add_user_access_status(connection: Connection) -> None:
    """Add ``users.access_status`` and the ``app_settings`` table.

    Every existing row becomes ``active`` through the column default, so
    pausing sign-ups later can never lock out someone who already has an
    account.  No setting row is seeded: an absent ``signups_open`` means open.
    Rerun-safe: the column is added only when missing, and a fresh database
    already has both from migrations that create tables from the models.
    """
    from app.models.app_setting import AppSetting
    from app.models.user import User

    AppSetting.__table__.create(connection, checkfirst=True)
    # A database stopped before ``users`` existed gets it in its current shape.
    User.__table__.create(connection, checkfirst=True)
    existing = {column["name"] for column in inspect(connection).get_columns("users")}
    if "access_status" not in existing:
        connection.execute(
            text("ALTER TABLE users ADD COLUMN access_status VARCHAR(16) " "NOT NULL DEFAULT 'active'")
        )


def _create_data_refresh_jobs_table(connection: Connection) -> None:
    """Create the durable ``data_refresh_jobs`` table."""
    from app.models.job import DataRefreshJob

    DataRefreshJob.__table__.create(connection, checkfirst=True)


def _upgrade_data_refresh_jobs_queue(connection: Connection) -> None:
    """Add lease metadata to databases created by migration 002.

    Migration 002 created the first version of the table.  ``ALTER TABLE`` is
    used here instead of recreating it so existing queued/running rows and the
    partial active-operation index survive an upgrade.  Fresh databases see
    all columns in the model-created table and therefore simply skip the
    additions.
    """
    table_name = "data_refresh_jobs"
    existing = {column["name"] for column in inspect(connection).get_columns(table_name)}
    additions = {
        "request_id": "VARCHAR(128)",
        "lease_owner": "VARCHAR(128)",
        "lease_expires_at": "TIMESTAMP WITH TIME ZONE"
        if connection.dialect.name == "postgresql"
        else "DATETIME",
        "heartbeat_at": "TIMESTAMP WITH TIME ZONE" if connection.dialect.name == "postgresql" else "DATETIME",
        "attempt_count": "INTEGER NOT NULL DEFAULT 0",
    }
    preparer = connection.dialect.identifier_preparer
    quoted_table = preparer.quote(table_name)
    for name, type_sql in additions.items():
        if name in existing:
            continue
        connection.execute(
            text(f"ALTER TABLE {quoted_table} ADD COLUMN " f"{preparer.quote(name)} {type_sql}")
        )

    # Old application databases may have had the table but not the index
    # (e.g. an interrupted 002 migration).  Keep the same database-enforced
    # duplicate-operation guarantee on every supported dialect.
    connection.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            "uq_data_refresh_jobs_active_operation "
            f"ON {quoted_table} (operation) "
            "WHERE status IN ('queued', 'running')"
        )
    )


def _create_event_catalog_tables(connection: Connection) -> None:
    """Create the writable canonical event and refresh-state tables.

    Version 005 is intentionally reserved for the event catalog.  Issue #25
    owns migration 004; the two migrations are expected to be adjacent after
    merge even though this branch is runnable on its own with a gap.
    """
    from app.models.event_catalog import EventCatalogEntry, EventCatalogRefresh

    EventCatalogEntry.__table__.create(connection, checkfirst=True)
    EventCatalogRefresh.__table__.create(connection, checkfirst=True)


def _create_athlete_catalog_tables(connection: Connection) -> None:
    """Create the application-owned canonical athlete catalog tables."""
    from app.models.athlete_catalog import AthleteCatalog, AthleteCatalogFreshness

    AthleteCatalog.__table__.create(connection, checkfirst=True)
    AthleteCatalogFreshness.__table__.create(connection, checkfirst=True)


def _create_athlete_mapping_tables(connection: Connection) -> None:
    """Create mapping state, decisions, decision candidates, and rejections."""
    from app.models.athlete_mapping import (
        AthleteMappingDecision,
        AthleteMappingDecisionCandidate,
        AthleteMappingLock,
        AthleteMappingRejection,
        ProviderAthleteMapping,
    )

    ProviderAthleteMapping.__table__.create(connection, checkfirst=True)
    AthleteMappingDecision.__table__.create(connection, checkfirst=True)
    # The candidate table references the decision it belongs to, so it is
    # created after the decision table.
    AthleteMappingDecisionCandidate.__table__.create(connection, checkfirst=True)
    AthleteMappingRejection.__table__.create(connection, checkfirst=True)
    AthleteMappingLock.__table__.create(connection, checkfirst=True)


def _create_athlete_mapping_contradictions_table(connection: Connection) -> None:
    """Create the typed contradictory evidence retained beside a decision.

    Migration 006 created the decision table this one references, so the child
    table is added on its own rather than by recreating it.  Existing decisions
    keep the representative evidence they were recorded on; only contradictions
    observed after the upgrade have rows here.
    """
    from app.models.athlete_mapping import AthleteMappingDecisionContradiction

    AthleteMappingDecisionContradiction.__table__.create(connection, checkfirst=True)


def _create_event_mapping_tables(connection: Connection) -> None:
    """Create event mapping state, decisions, candidates, and rejections.

    Migration 005 created the canonical event catalog these rows resolve
    against; the mapping state itself is owned here rather than there, exactly
    as migration 006 owns provider athlete mapping state.
    """
    from app.models.event_mapping import (
        EventMappingDecision,
        EventMappingDecisionCandidate,
        EventMappingDecisionContradiction,
        EventMappingLock,
        EventMappingRejection,
        ProviderEventMapping,
    )

    ProviderEventMapping.__table__.create(connection, checkfirst=True)
    EventMappingDecision.__table__.create(connection, checkfirst=True)
    # The candidate and contradiction tables reference the decision they belong
    # to, so they are created after the decision table.
    EventMappingDecisionCandidate.__table__.create(connection, checkfirst=True)
    EventMappingDecisionContradiction.__table__.create(connection, checkfirst=True)
    EventMappingRejection.__table__.create(connection, checkfirst=True)
    EventMappingLock.__table__.create(connection, checkfirst=True)


def _create_stats_freshness_table(connection: Connection) -> None:
    """Create governed completion records for stats-surface publications."""
    from app.models.stats_freshness import StatsRefresh

    StatsRefresh.__table__.create(connection, checkfirst=True)


def _create_player_pool_snapshot_table(connection: Connection) -> None:
    """Create persisted governed Player Pool observations."""
    from app.models.player_pool_snapshot import PlayerPoolSnapshot

    PlayerPoolSnapshot.__table__.create(connection, checkfirst=True)


def _create_player_game_log_tables(connection: Connection) -> None:
    """Create canonical player-game facts and season publication metadata."""
    from app.models.player_game_log import PlayerGameLog, PlayerGameLogRefresh

    PlayerGameLog.__table__.create(connection, checkfirst=True)
    PlayerGameLogRefresh.__table__.create(connection, checkfirst=True)


def _create_team_matchup_fact_tables(connection: Connection) -> None:
    """Create raw team-window facts and per-surface observations.

    Migration 012 is reserved for issue #57 and follows the player-log
    prerequisite's migration 011 (#56) in integrated history.
    """
    from app.models.team_matchup import (
        TeamMatchupFactRow,
        TeamMatchupSurfaceObservationRow,
    )

    TeamMatchupFactRow.__table__.create(connection, checkfirst=True)
    TeamMatchupSurfaceObservationRow.__table__.create(connection, checkfirst=True)


def _add_team_matchup_ledger_lineage(connection: Connection) -> None:
    """Add ledger checksum and source-lineage columns to matchup read models.

    Migration 034 is reserved for issue #114.  Ledger-owned facts and surface
    observations record the exact governed game IDs they aggregated plus the
    deterministic ledger checksum of that selected game set.  Existing
    provider-collected rows keep ``NULL`` for both columns.
    """
    preparer = connection.dialect.identifier_preparer
    for table_name in ("team_matchup_facts", "team_matchup_surface_observations"):
        table = preparer.quote(table_name)
        existing = {column["name"] for column in inspect(connection).get_columns(table_name)}
        if "game_ids" not in existing:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN game_ids TEXT"))
        if "ledger_checksum" not in existing:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN ledger_checksum VARCHAR(64)"))
        if "source_observation_ids" not in existing:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN source_observation_ids TEXT"))
        if "game_set_checksum" not in existing:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN game_set_checksum VARCHAR(64)"))
        if "cutoff" not in existing:
            cutoff_type = (
                "TIMESTAMP WITH TIME ZONE" if connection.dialect.name == "postgresql" else "DATETIME"
            )
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN cutoff {cutoff_type}"))
        if "recomposition_reason" not in existing:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN recomposition_reason VARCHAR(128)"))


def _upgrade_correction_propagation(connection: Connection) -> None:
    """Add durable correction metadata without changing the migration head.

    The correction seam was added after migration 034 had already shipped in
    some environments.  Keeping this additive upgrade in migration 036 makes
    both fresh and upgraded temporary databases expose the same contract while
    preserving the repository's linear migration history.
    """
    preparer = connection.dialect.identifier_preparer
    timestamp_type = "TIMESTAMP WITH TIME ZONE" if connection.dialect.name == "postgresql" else "DATETIME"
    additions = {
        "composition_jobs": {
            "trigger_game_id": "VARCHAR(64)",
            "trigger_game_ids": "TEXT NOT NULL DEFAULT '[]'",
            "affected_team_ids": "TEXT NOT NULL DEFAULT '[]'",
            "source_observation_ids": "TEXT NOT NULL DEFAULT '[]'",
            "recomposition_reason": "VARCHAR(128)",
            "ledger_checksum": "VARCHAR(64)",
            "game_set_checksum": "VARCHAR(64)",
            "ledger_evidence": "TEXT NOT NULL DEFAULT '{}'",
            "generation": "INTEGER NOT NULL DEFAULT 1",
            "claimed_generation": "INTEGER",
        },
        "team_matchup_facts": {
            "source_observation_ids": "TEXT",
            "game_set_checksum": "VARCHAR(64)",
            "cutoff": timestamp_type,
            "recomposition_reason": "VARCHAR(128)",
        },
        "team_matchup_surface_observations": {
            "source_observation_ids": "TEXT",
            "game_set_checksum": "VARCHAR(64)",
            "cutoff": timestamp_type,
            "recomposition_reason": "VARCHAR(128)",
        },
    }
    correction_columns_added = False
    for table_name, table_additions in additions.items():
        existing = {column["name"] for column in inspect(connection).get_columns(table_name)}
        table = preparer.quote(table_name)
        for name, type_sql in table_additions.items():
            if name in existing:
                continue
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {preparer.quote(name)} {type_sql}"))
            correction_columns_added |= table_name == "composition_jobs"

    # The compatibility backfill is only safe while the correction columns are
    # being introduced.  Re-running migrations is a normal startup operation;
    # once the schema is current, rewriting a live row could clear a worker's
    # claim while it is composing.
    if correction_columns_added:
        _backfill_correction_lineage(connection)


def _add_team_matchup_provider_provenance(connection: Connection) -> None:
    """Add immutable provider-window evidence to legacy matchup rows.

    Existing rows are deliberately not backfilled: a nullable/date-only row
    cannot prove its original authority or provider window and parity must
    reject it until a fresh materialization replaces it.
    """
    preparer = connection.dialect.identifier_preparer
    inspector = inspect(connection)
    for table_name in ("team_matchup_facts", "team_matchup_surface_observations"):
        if not inspector.has_table(table_name):
            continue
        existing = {column["name"] for column in inspector.get_columns(table_name)}
        table = preparer.quote(table_name)
        for name, type_sql in {
            "manifest_id": "VARCHAR(128)",
            "event_catalog_publication_id": "VARCHAR(128)",
            "event_catalog_checksum": "VARCHAR(64)",
            "provider_window_identity": "TEXT",
        }.items():
            if name not in existing:
                connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {preparer.quote(name)} {type_sql}"))


def _backfill_correction_lineage(connection: Connection) -> None:
    """Upgrade legacy singular/scalar queue lineage into keyed evidence.

    The additive columns intentionally had harmless defaults so old writes
    could continue during a rolling deploy.  A default ``[]``/``{}`` is not
    evidence, though: once the writer is upgraded, old queued rows must retain
    their singular trigger and checksum rather than silently becoming an
    unrelated empty job.
    """

    import hashlib
    import json

    table = Table("composition_jobs", MetaData(), autoload_with=connection)

    def parsed_list(value) -> list[str]:
        if value is None or value == "":
            return []
        try:
            parsed = json.loads(value) if isinstance(value, str) else value
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
        if isinstance(parsed, list):
            return [str(item) for item in parsed if isinstance(item, (str, int)) and str(item)]
        if isinstance(parsed, (str, int)) and not isinstance(parsed, bool):
            return [str(parsed)]
        return []

    def parsed_mapping(value) -> dict[str, str]:
        if value is None or value == "":
            return {}
        try:
            parsed = json.loads(value) if isinstance(value, str) else value
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {
            str(game_id): str(checksum)
            for game_id, checksum in parsed.items()
            if isinstance(game_id, (str, int))
            and isinstance(checksum, (str, int))
            and str(game_id)
            and str(checksum)
        }

    rows = connection.execute(select(table)).mappings().all()
    for row in rows:
        trigger_ids = parsed_list(row.get("trigger_game_ids"))
        legacy_trigger = row.get("trigger_game_id")
        if not trigger_ids and legacy_trigger:
            trigger_ids = [str(legacy_trigger)]
        evidence = parsed_mapping(row.get("ledger_evidence"))
        # Legacy rows had only one checksum, so it can safely be bound to
        # the singular trigger.  For malformed multi-trigger legacy rows,
        # retain the evidence as one deterministic fallback rather than
        # inventing a checksum for an unknown game.
        if not evidence and len(trigger_ids) == 1 and row.get("ledger_checksum"):
            evidence = {trigger_ids[0]: str(row["ledger_checksum"])}
        if not trigger_ids and evidence:
            trigger_ids = sorted(evidence)
        if not trigger_ids and not evidence and not row.get("trigger_game_id"):
            # There is no legacy evidence to recover; normalize only the
            # generation so future claims are still versioned.  A live claim
            # is not compatibility data and must survive this upgrade.
            values = {"generation": max(int(row.get("generation") or 0), 1)}
            connection.execute(table.update().where(table.c.job_id == row["job_id"]).values(**values))
            continue
        trigger_ids = sorted(set(trigger_ids) | set(evidence))
        if evidence:
            encoded_evidence = json.dumps(
                dict(sorted(evidence.items())), sort_keys=True, separators=(",", ":")
            )
            if len(evidence) == 1:
                checksum = next(iter(evidence.values()))
            else:
                checksum = hashlib.sha256(encoded_evidence.encode()).hexdigest()
        else:
            encoded_evidence = "{}"
            checksum = row.get("ledger_checksum")
        encoded_ids = json.dumps(trigger_ids, separators=(",", ":"))
        values = {
            "trigger_game_ids": encoded_ids,
            "trigger_game_id": trigger_ids[0] if len(trigger_ids) == 1 else None,
            "ledger_evidence": encoded_evidence,
            "ledger_checksum": checksum,
            "game_set_checksum": hashlib.sha256(
                json.dumps(trigger_ids, separators=(",", ":")).encode()
            ).hexdigest(),
            "generation": max(int(row.get("generation") or 0), 1),
        }
        connection.execute(table.update().where(table.c.job_id == row["job_id"]).values(**values))


def _add_team_matchup_publication_lineage(connection: Connection) -> None:
    """Add immutable NBA publication lineage to matchup read models.

    Publication-backed facts and observations retain the source publication,
    coverage cutoff, freshness classification, and version that were used at
    composition time.  Legacy and ledger-owned rows remain nullable.
    """
    preparer = connection.dialect.identifier_preparer
    additions = {
        "publication_id": "VARCHAR(128)",
        "publication_cutoff": "VARCHAR(64)",
        "publication_freshness": "VARCHAR(32)",
        "publication_version": "INTEGER",
    }
    for table_name in ("team_matchup_facts", "team_matchup_surface_observations"):
        table = preparer.quote(table_name)
        existing = {column["name"] for column in inspect(connection).get_columns(table_name)}
        for name, type_sql in additions.items():
            if name in existing:
                continue
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN " f"{preparer.quote(name)} {type_sql}"))


def _backfill_governed_catalog_freshness(connection: Connection) -> None:
    """Expose accepted governed catalogs through canonical freshness reads."""

    metadata = MetaData()
    publications = Table("collection_catalog_publications", metadata, autoload_with=connection)
    events = Table("event_catalog", metadata, autoload_with=connection)
    event_freshness = Table("event_catalog_refreshes", metadata, autoload_with=connection)
    athletes = Table("athlete_catalog", metadata, autoload_with=connection)
    athlete_freshness = Table("athlete_catalog_freshness", metadata, autoload_with=connection)

    latest = connection.execute(
        select(
            publications.c.catalog_type,
            publications.c.season,
            func.max(publications.c.published_at).label("published_at"),
        )
        .where(publications.c.complete.is_(True))
        .group_by(publications.c.catalog_type, publications.c.season)
    ).mappings()
    for publication in latest:
        catalog_type = str(publication["catalog_type"])
        season = str(publication["season"])
        published_at = publication["published_at"]
        if catalog_type == "event":
            row_count = int(
                connection.scalar(select(func.count()).select_from(events).where(events.c.season == season))
                or 0
            )
            existing = connection.scalar(
                select(event_freshness.c.season).where(event_freshness.c.season == season)
            )
            values = {
                "last_attempt_at": published_at,
                "last_success_at": published_at,
                "failure_summary": None,
                "event_count": row_count,
            }
            if existing is None:
                connection.execute(insert(event_freshness).values(season=season, **values))
            else:
                connection.execute(
                    event_freshness.update().where(event_freshness.c.season == season).values(**values)
                )
            continue
        if catalog_type != "athlete":
            continue
        row_count = int(
            connection.scalar(select(func.count()).select_from(athletes).where(athletes.c.season == season))
            or 0
        )
        existing = connection.scalar(
            select(athlete_freshness.c.season).where(athlete_freshness.c.season == season)
        )
        values = {
            "last_success_at": published_at,
            "last_success_row_count": row_count,
            "last_failure_summary": None,
            "updated_at": published_at,
        }
        if existing is None:
            connection.execute(insert(athlete_freshness).values(season=season, **values))
        else:
            connection.execute(
                athlete_freshness.update().where(athlete_freshness.c.season == season).values(**values)
            )


def _create_player_diet_fact_tables(connection: Connection) -> None:
    """Create Season player Diet facts and per-Base observations."""
    from app.models.player_diet import (
        PlayerDietFactRow,
        PlayerDietSurfaceObservationRow,
    )

    PlayerDietFactRow.__table__.create(connection, checkfirst=True)
    PlayerDietSurfaceObservationRow.__table__.create(connection, checkfirst=True)


def _create_injury_snapshot_table(connection: Connection) -> None:
    """Create raw and normalized matchup injury snapshots."""
    from app.models.injury_snapshot import InjurySnapshot

    InjurySnapshot.__table__.create(connection, checkfirst=True)


def _share_injury_source_snapshots(connection: Connection) -> None:
    """Add append-only league evidence and references from per-game snapshots."""
    from app.models.injury_snapshot import InjurySourceSnapshot

    InjurySourceSnapshot.__table__.create(connection, checkfirst=True)
    existing = {column["name"] for column in inspect(connection).get_columns("injury_snapshots")}
    preparer = connection.dialect.identifier_preparer
    table = preparer.quote("injury_snapshots")
    if "source_snapshot_id" not in existing:
        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN source_snapshot_id INTEGER"))
    if "unresolved_team_entry_count" not in existing:
        connection.execute(
            text(f"ALTER TABLE {table} ADD COLUMN unresolved_team_entry_count " "INTEGER NOT NULL DEFAULT 0")
        )


def _upgrade_player_game_log_primitives(connection: Connection) -> None:
    """Expand durable game logs to the full legacy primitive set (#66).

    Migration 011 created the player-game facts with the subset the Matchups
    surface consumed.  The staged PBP migration adds every primitive the legacy
    endpoint needs, plus per-game synchronization evidence and an explicit
    complete/in-progress publication status on the season sidecar.  Existing
    rows are retained with zero counts for the new fields; a fresh database
    already carries the full model schema and skips the additions.
    """
    from app.models.player_game_log import PlayerGameLogSync

    PlayerGameLogSync.__table__.create(connection, checkfirst=True)
    preparer = connection.dialect.identifier_preparer
    logs_table = preparer.quote("player_game_logs")
    existing_logs = {column["name"] for column in inspect(connection).get_columns("player_game_logs")}
    additions = {
        "free_throws_made": "INTEGER NOT NULL DEFAULT 0",
        "free_throws_attempted": "INTEGER NOT NULL DEFAULT 0",
        "offensive_rebounds": "INTEGER NOT NULL DEFAULT 0",
        "defensive_rebounds": "INTEGER NOT NULL DEFAULT 0",
        "personal_fouls": "INTEGER NOT NULL DEFAULT 0",
    }
    for name, type_sql in additions.items():
        if name in existing_logs:
            continue
        connection.execute(text(f"ALTER TABLE {logs_table} ADD COLUMN " f"{preparer.quote(name)} {type_sql}"))
    refreshes_table = preparer.quote("player_game_log_refreshes")
    existing_refreshes = {
        column["name"] for column in inspect(connection).get_columns("player_game_log_refreshes")
    }
    if "publication_status" not in existing_refreshes:
        connection.execute(
            text(
                f"ALTER TABLE {refreshes_table} ADD COLUMN "
                "publication_status VARCHAR(16) NOT NULL DEFAULT 'in_progress'"
            )
        )


def _create_collection_control_plane_tables(connection: Connection) -> None:
    """Create the additive Railway collection-control schema (#84)."""
    from app.models.collection_control import (
        ActiveSeason,
        AuditEvent,
        BootstrapRequest,
        CatalogPublication,
        CollectionAlert,
        CollectionCycle,
        CollectionManifest,
        CollectionObservation,
        CollectorIdentity,
        CollectorLease,
        CollectorTokenReplay,
        CollectorUsage,
        CompositionJob,
        PublicationObservation,
        PublicationPointer,
        PublicationStream,
        PublicationVersion,
        ReconciliationItem,
        ValidationSummary,
    )

    # Creation order is intentionally explicit for PostgreSQL deployments and
    # keeps this migration usable on SQLite temporary databases.
    for model in (
        ActiveSeason,
        BootstrapRequest,
        CatalogPublication,
        CollectionManifest,
        CollectorIdentity,
        CollectionObservation,
        PublicationStream,
        PublicationVersion,
        PublicationObservation,
        PublicationPointer,
        CompositionJob,
        CollectorTokenReplay,
        CollectorLease,
        CollectionCycle,
        AuditEvent,
        ReconciliationItem,
        CollectionAlert,
        CollectorUsage,
        ValidationSummary,
    ):
        model.__table__.create(connection, checkfirst=True)


def _upgrade_collection_operations(connection: Connection) -> None:
    """Add cycle, audit, alert, usage, and reconciliation evidence (#84)."""
    from app.models.collection_control import (
        AuditEvent,
        CollectionAlert,
        CollectionCycle,
        CollectorUsage,
        ReconciliationItem,
        ValidationSummary,
    )

    for model in (
        CollectionCycle,
        AuditEvent,
        ReconciliationItem,
        CollectionAlert,
        CollectorUsage,
        ValidationSummary,
    ):
        model.__table__.create(connection, checkfirst=True)


def _upgrade_surface_registry(connection: Connection) -> None:
    """Add explicit schema/completeness/freshness registry metadata."""
    table = "publication_streams"
    existing = {column["name"] for column in inspect(connection).get_columns(table)}
    preparer = connection.dialect.identifier_preparer
    quoted = preparer.quote(table)
    additions = {
        "schema_versions": "TEXT NOT NULL DEFAULT '[1, 2]'",
        "completeness_rule": "VARCHAR(128) NOT NULL DEFAULT 'base_complete'",
        "freshness_rule": "VARCHAR(128) NOT NULL DEFAULT 'cutoff_current'",
    }
    for name, type_sql in additions.items():
        if name not in existing:
            connection.execute(text(f"ALTER TABLE {quoted} ADD COLUMN {preparer.quote(name)} {type_sql}"))


def _upgrade_operator_control(connection: Connection) -> None:
    from app.models.collection_control import CredentialDelivery, GovernedNotApplicable, OperatorJob

    for model in (GovernedNotApplicable, OperatorJob, CredentialDelivery):
        model.__table__.create(connection, checkfirst=True)
    # Preserve provenance for databases that applied the original control
    # plane before manifest-bound completeness was introduced.  Fresh
    # databases receive these columns from the model-driven create above.
    preparer = connection.dialect.identifier_preparer
    for table, column in (("collection_observations", "manifest_id"), ("composition_jobs", "manifest_id")):
        existing = {item["name"] for item in inspect(connection).get_columns(table)}
        if column not in existing:
            connection.execute(
                text(
                    f"ALTER TABLE {preparer.quote(table)} ADD COLUMN " f"{preparer.quote(column)} VARCHAR(36)"
                )
            )


def _upgrade_collector_surface_authorization(connection: Connection) -> None:
    """Bind collector identities to owner/provider/surface and add leases."""

    from app.models.collection_control import CollectorLease

    CollectorLease.__table__.create(connection, checkfirst=True)
    table = "collector_identities"
    existing = {column["name"] for column in inspect(connection).get_columns(table)}
    preparer = connection.dialect.identifier_preparer
    additions = {
        "owner": "VARCHAR(64) NOT NULL DEFAULT 'residential_collector'",
        "providers": "TEXT NOT NULL DEFAULT '[]'",
        "surfaces": "TEXT NOT NULL DEFAULT '[]'",
    }
    for name, type_sql in additions.items():
        if name not in existing:
            connection.execute(
                text(f"ALTER TABLE {preparer.quote(table)} ADD COLUMN " f"{preparer.quote(name)} {type_sql}")
            )


def _upgrade_provenance_and_reconciliation(connection: Connection) -> None:
    """Normalize publication provenance and dedupe unresolved identities."""

    from app.models.collection_control import PublicationObservation

    PublicationObservation.__table__.create(connection, checkfirst=True)
    table = "collection_reconciliation_items"
    existing = {column["name"] for column in inspect(connection).get_columns(table)}
    preparer = connection.dialect.identifier_preparer
    if "dedupe_key" not in existing:
        connection.execute(
            text(
                f"ALTER TABLE {preparer.quote(table)} ADD COLUMN "
                f"{preparer.quote('dedupe_key')} VARCHAR(128)"
            )
        )
    connection.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS "
            f"{preparer.quote('uq_reconciliation_dedupe_key')} ON "
            f"{preparer.quote(table)} ({preparer.quote('dedupe_key')}) "
            "WHERE dedupe_key IS NOT NULL"
        )
    )


def _create_canonical_game_ledger_tables(connection: Connection) -> None:
    """Create the inactive Canonical Game Ledger publication family (#86)."""

    from app.models.canonical_game_ledger import (
        CanonicalGameLedgerGame,
        CanonicalGameLedgerPlayerFact,
        CanonicalGameLedgerTeamFact,
        LedgerBackfillState,
        LedgerPublication,
    )

    # The game row is the parent for both complete fact sets.  Explicit order
    # keeps PostgreSQL foreign-key additions safe when the models gain them.
    for model in (
        CanonicalGameLedgerGame,
        CanonicalGameLedgerTeamFact,
        CanonicalGameLedgerPlayerFact,
        LedgerBackfillState,
        LedgerPublication,
    ):
        model.__table__.create(connection, checkfirst=True)


def _repair_canonical_game_ledger_tables(connection: Connection) -> None:
    """Recreate ledger tables missing from databases that recorded migration 024."""
    _create_canonical_game_ledger_tables(connection)


def _create_ledger_raw_row_evidence(connection: Connection) -> None:
    """Create the immutable complete PBP row archive for accepted games (#112).

    Games accepted before this migration were archived only as typed facts:
    they carry ``raw_checksum`` NULL and no ``canonical_game_ledger_raw_rows``
    rows.  The backfill re-fetches and re-archives them
    (``game_ids_without_raw_evidence``) before a season reports complete, so
    every accepted governed game eventually retains both team-summary and every
    player-row evidence.
    """

    from app.models.canonical_game_ledger import LedgerGameRowEvidence

    LedgerGameRowEvidence.__table__.create(connection, checkfirst=True)
    # A corrected source observation can change only the raw archived rows
    # while typed primitives remain identical.  The game identity row carries
    # a separate raw-evidence checksum so such a correction still atomically
    # replaces evidence instead of replaying as an idempotent no-op.
    table = "canonical_game_ledger_games"
    columns = {column["name"] for column in inspect(connection).get_columns(table)}
    if "raw_checksum" not in columns:
        connection.execute(
            text(
                f"ALTER TABLE {connection.dialect.identifier_preparer.quote(table)} "
                "ADD COLUMN raw_checksum VARCHAR(64)"
            )
        )


def _create_ledger_observation_evidence(connection: Connection) -> None:
    """Persist a durable reference for every accepted ledger observation (#113).

    A corrected game atomically replaces its typed facts and its archived raw
    rows, so the game row's current ``source_observation_id`` no longer names
    superseded observations.  This reference table keeps the observation ID of
    every observation that ever supplied an accepted game durable and
    queryable, so canonical-ledger evidence is exempt from the generic
    observation retention window and stays replayable and auditable
    indefinitely.  Existing accepted games are backfilled so historical
    evidence is protected immediately; only observations that still exist in
    ``collection_observations`` are referenced (the repair seam writes
    candidates without a staged observation).
    """

    from app.models.canonical_game_ledger import LedgerObservationEvidence

    LedgerObservationEvidence.__table__.create(connection, checkfirst=True)
    connection.execute(
        text(
            "INSERT INTO canonical_game_ledger_observation_evidence "
            "(observation_id, game_id, created_at) "
            "SELECT DISTINCT source_observation_id, game_id, CURRENT_TIMESTAMP "
            "FROM canonical_game_ledger_games "
            "WHERE source_observation_id IS NOT NULL "
            "AND EXISTS ("
            "  SELECT 1 FROM collection_observations "
            "  WHERE collection_observations.observation_id = "
            "    canonical_game_ledger_games.source_observation_id"
            ") "
            "ON CONFLICT (observation_id) DO NOTHING"
        )
    )


def _upgrade_collector_release_status(connection: Connection) -> None:
    """Persist bounded machine release evidence for operator diagnostics."""

    table = "collector_identities"
    existing = {column["name"] for column in inspect(connection).get_columns(table)}
    preparer = connection.dialect.identifier_preparer
    additions = {
        "release_version": "VARCHAR(64)",
        "release_checksum": "VARCHAR(64)",
    }
    for name, type_sql in additions.items():
        if name not in existing:
            connection.execute(
                text(f"ALTER TABLE {preparer.quote(table)} ADD COLUMN " f"{preparer.quote(name)} {type_sql}")
            )


def _create_ledger_parity_artifacts(connection: Connection) -> None:
    """Persist required semantic parity adjudication evidence (#86)."""

    from app.models.canonical_game_ledger import LedgerParityArtifact

    LedgerParityArtifact.__table__.create(connection, checkfirst=True)


def _repair_publication_provenance_foreign_keys(connection: Connection) -> None:
    """Repair the transient #86 self-FK and add both provenance FKs."""

    from app.models.collection_control import PublicationObservation, PublicationVersion

    inspector = inspect(connection)
    parity_table = "canonical_game_ledger_parity_artifacts"
    parity_columns = {column["name"] for column in inspector.get_columns(parity_table)}
    additions = {
        "decision": "VARCHAR(16)",
        "adjudicated_by": "VARCHAR(128)",
        "adjudicated_at": "TIMESTAMP",
        "adjudication_reason": "VARCHAR(255)",
    }
    for name, type_sql in additions.items():
        if name not in parity_columns:
            connection.execute(text(f"ALTER TABLE {parity_table} ADD COLUMN {name} {type_sql}"))
    if connection.dialect.name == "sqlite":
        version_rows = connection.execute(text("SELECT * FROM publication_versions")).mappings().all()
        provenance_rows = connection.execute(text("SELECT * FROM publication_observations")).mappings().all()
        connection.execute(text("DROP TABLE publication_observations"))
        connection.execute(text("DROP TABLE publication_versions"))
        PublicationVersion.__table__.create(connection)
        PublicationObservation.__table__.create(connection)
        if version_rows:
            connection.execute(PublicationVersion.__table__.insert(), [dict(row) for row in version_rows])
        if provenance_rows:
            accepted = {
                row["observation_id"]
                for row in connection.execute(
                    text("SELECT observation_id FROM collection_observations")
                ).mappings()
            }
            versions = {row["publication_id"] for row in version_rows}
            valid = [
                dict(row)
                for row in provenance_rows
                if row["publication_id"] in versions and row["observation_id"] in accepted
            ]
            if valid:
                connection.execute(PublicationObservation.__table__.insert(), valid)
        return
    for foreign_key in inspector.get_foreign_keys("publication_versions"):
        if foreign_key.get("referred_table") == "publication_versions" and foreign_key.get("name"):
            connection.execute(
                text(f'ALTER TABLE publication_versions DROP CONSTRAINT "{foreign_key["name"]}"')
            )
    existing = {
        (tuple(foreign_key.get("constrained_columns") or ()), foreign_key.get("referred_table"))
        for foreign_key in inspector.get_foreign_keys("publication_observations")
    }
    if (("publication_id",), "publication_versions") not in existing:
        connection.execute(
            text(
                "ALTER TABLE publication_observations ADD CONSTRAINT "
                "fk_publication_observations_publication FOREIGN KEY (publication_id) "
                "REFERENCES publication_versions(publication_id) ON DELETE CASCADE"
            )
        )
    if (("observation_id",), "collection_observations") not in existing:
        connection.execute(
            text(
                "ALTER TABLE publication_observations ADD CONSTRAINT "
                "fk_publication_observations_observation FOREIGN KEY (observation_id) "
                "REFERENCES collection_observations(observation_id) ON DELETE RESTRICT"
            )
        )


def _bind_ledger_parity_to_publications(connection: Connection) -> None:
    """Bind new parity evidence to the exact candidate payload it rehearsed."""

    from app.models.canonical_game_ledger import LedgerParityArtifact

    table = "canonical_game_ledger_parity_artifacts"
    inspector = inspect(connection)
    columns = {column["name"] for column in inspector.get_columns(table)}
    if connection.dialect.name == "sqlite":
        legacy_rows = connection.execute(text(f"SELECT * FROM {table}")).mappings().all()
        connection.execute(text(f"DROP TABLE {table}"))
        LedgerParityArtifact.__table__.create(connection)
        # Evidence produced before candidate binding cannot authorize a
        # publication.  Deliberately do not copy it into the stricter table.
        del legacy_rows
        return
    preparer = connection.dialect.identifier_preparer
    if "publication_id" not in columns:
        connection.execute(text(f"ALTER TABLE {preparer.quote(table)} ADD COLUMN publication_id VARCHAR(36)"))
    if "payload_checksum" not in columns:
        connection.execute(
            text(f"ALTER TABLE {preparer.quote(table)} ADD COLUMN payload_checksum VARCHAR(64)")
        )
    # Old unbound evidence is intentionally retired because it cannot prove
    # the semantics of a current candidate.
    connection.execute(text(f"DELETE FROM {preparer.quote(table)} WHERE publication_id IS NULL"))
    connection.execute(text(f"ALTER TABLE {preparer.quote(table)} ALTER COLUMN publication_id SET NOT NULL"))
    connection.execute(
        text(f"ALTER TABLE {preparer.quote(table)} ALTER COLUMN payload_checksum SET NOT NULL")
    )
    foreign_keys = inspect(connection).get_foreign_keys(table)
    if not any(key.get("referred_table") == "publication_versions" for key in foreign_keys):
        connection.execute(
            text(
                f"ALTER TABLE {preparer.quote(table)} ADD CONSTRAINT "
                "fk_ledger_parity_publication FOREIGN KEY (publication_id) "
                "REFERENCES publication_versions(publication_id) ON DELETE CASCADE"
            )
        )


def _create_collector_status_transitions(connection: Connection) -> None:
    """Create append-only bounded machine lifecycle evidence."""

    from app.models.collection_control import CollectorStatusTransition

    CollectorStatusTransition.__table__.create(connection, checkfirst=True)


def _create_publication_activations(connection: Connection) -> None:
    """Persist explicit per-stream database-first activation evidence."""

    from app.models.collection_control import PublicationActivation

    PublicationActivation.__table__.create(connection, checkfirst=True)


def _upgrade_publication_activation_constraints(connection: Connection) -> None:
    """Bind activation evidence to an immutable candidate exactly once.

    Migration 029 intentionally introduced the additive evidence table without
    a relationship so it could be replayed alongside the parallel #85/#86
    histories.  This follow-up adds the durable foreign key and uniqueness
    rule.  PostgreSQL can alter the table in place; SQLite needs the small
    table-rebuild form because it cannot add a table-level foreign key.
    """

    from app.models.collection_control import PublicationActivation

    table_name = PublicationActivation.__tablename__
    inspector = inspect(connection)
    foreign_keys = inspector.get_foreign_keys(table_name)
    has_publication_fk = any(
        key.get("referred_table") == "publication_versions"
        and "publication_id" in set(key.get("constrained_columns") or ())
        for key in foreign_keys
    )
    unique_indexes = inspector.get_indexes(table_name)
    has_unique_activation = any(
        index.get("name") == "uq_publication_activations_stream_publication"
        and index.get("unique")
        and tuple(index.get("column_names") or ()) == ("stream_key", "publication_id")
        for index in unique_indexes
    )

    if connection.dialect.name == "sqlite" and not has_publication_fk:
        preparer = connection.dialect.identifier_preparer
        old = preparer.quote(table_name)
        rebuilt_name = f"{table_name}__030"
        rebuilt = preparer.quote(rebuilt_name)
        # The migration runner executes each migration in a transaction.  A
        # SQLite foreign_keys pragma change inside that transaction is a no-op
        # (and would make the rebuild appear to work while leaving the
        # connection in an ambiguous integrity state).  The activation table
        # has no inbound references, so it can be rebuilt with enforcement on.
        # Fail closed if a caller supplied a connection that did not preserve
        # the application's invariant.
        if connection.exec_driver_sql("PRAGMA foreign_keys").scalar() != 1:
            raise RuntimeError("migration 030 requires SQLite foreign_keys enforcement")
        connection.execute(
            text(
                f"CREATE TABLE {rebuilt} ("
                "activation_id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "stream_key VARCHAR(96) NOT NULL, "
                "publication_id VARCHAR(36) NOT NULL, "
                "actor VARCHAR(128) NOT NULL, "
                "reason VARCHAR(255) NOT NULL, "
                "fence INTEGER NOT NULL, "
                "created_at DATETIME NOT NULL, "
                "CONSTRAINT fk_publication_activation_publication "
                "FOREIGN KEY(publication_id) REFERENCES publication_versions(publication_id) "
                "ON DELETE RESTRICT"
                ")"
            )
        )
        connection.execute(
            text(
                f"INSERT INTO {rebuilt} "
                "(activation_id, stream_key, publication_id, actor, reason, fence, created_at) "
                f"SELECT activation_id, stream_key, publication_id, actor, reason, fence, created_at FROM {old}"
            )
        )
        connection.execute(text(f"DROP TABLE {old}"))
        connection.execute(text(f"ALTER TABLE {rebuilt} RENAME TO {old}"))
        connection.execute(
            text(
                f"CREATE INDEX ix_publication_activations_stream_created "
                f"ON {old} (stream_key, created_at)"
            )
        )
        connection.execute(
            text(
                f"CREATE UNIQUE INDEX uq_publication_activations_stream_publication "
                f"ON {old} (stream_key, publication_id)"
            )
        )
        if connection.exec_driver_sql("PRAGMA foreign_keys").scalar() != 1:
            raise RuntimeError("migration 030 left SQLite foreign_keys enforcement disabled")
        return

    if not has_publication_fk:
        connection.execute(
            text(
                f"ALTER TABLE {connection.dialect.identifier_preparer.quote(table_name)} "
                "ADD CONSTRAINT fk_publication_activation_publication "
                "FOREIGN KEY (publication_id) REFERENCES publication_versions(publication_id) "
                "ON DELETE RESTRICT"
            )
        )
    if not has_unique_activation:
        connection.execute(
            text(
                f"CREATE UNIQUE INDEX uq_publication_activations_stream_publication "
                f"ON {connection.dialect.identifier_preparer.quote(table_name)} "
                "(stream_key, publication_id)"
            )
        )


def _create_publication_player_game_log_projection(
    connection: Connection,
) -> None:
    """Create and backfill immutable player-log rows keyed by publication."""

    _upgrade_correction_propagation(connection)

    from app.models.collection_control import PublicationVersion
    from app.models.player_game_log import PublicationPlayerGameLog
    from app.services.database_first_activation import PublicationPayloadError
    from app.services.player_game_log_projection import (
        write_player_game_log_projection,
    )

    projection_table = PublicationPlayerGameLog.__table__
    projection_table.create(connection, checkfirst=True)
    projected_ids = set(connection.execute(select(projection_table.c.publication_id).distinct()).scalars())
    publication_table = PublicationVersion.__table__
    publications = connection.execute(
        select(
            publication_table.c.publication_id,
            publication_table.c.season,
            publication_table.c.payload,
        ).where(publication_table.c.stream_key == "player_game_logs")
    ).mappings()
    for publication in publications:
        publication_id = str(publication["publication_id"])
        if publication_id in projected_ids:
            continue
        try:
            write_player_game_log_projection(
                connection,
                publication_id,
                publication["payload"],
                season=str(publication["season"]),
            )
        except PublicationPayloadError:
            # Existing malformed publications already read as unavailable.
            # Preserve that fail-closed state instead of blocking deployment.
            continue


def _create_projection_archive_tables(connection: Connection) -> None:
    """Create immutable projection evidence and its live read model."""

    from app.models.projection_archive import (
        LatestPlayerProjection,
        ProjectionArchiveScopeLock,
        ProjectionMaterializationGeneration,
        ProjectionObservation,
        ProjectionProviderSnapshot,
        ProviderPoll,
    )

    # Foreign-key dependencies determine the portable creation order.
    ProjectionArchiveScopeLock.__table__.create(connection, checkfirst=True)
    ProjectionProviderSnapshot.__table__.create(connection, checkfirst=True)
    ProviderPoll.__table__.create(connection, checkfirst=True)
    ProjectionMaterializationGeneration.__table__.create(connection, checkfirst=True)
    ProjectionObservation.__table__.create(connection, checkfirst=True)
    LatestPlayerProjection.__table__.create(connection, checkfirst=True)


def _create_sportsbook_odds_tables(connection: Connection) -> None:
    """Create the sportsbook player-prop store (#377).  Repeatable."""

    from app.models.sportsbook_odds import (
        OddsApiPoll,
        OddsApiQuotaState,
        SportsbookPropLatest,
        SportsbookPropQuote,
    )

    for model in (
        OddsApiPoll,
        SportsbookPropQuote,
        SportsbookPropLatest,
        OddsApiQuotaState,
    ):
        model.__table__.create(connection, checkfirst=True)


def downgrade_sportsbook_odds(connection: Connection) -> None:
    """Reverse ``063_sportsbook_odds``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change
    is provably reversible: it drops only the four tables the migration made
    and nothing that shares their names with older data.
    """

    from app.models.sportsbook_odds import (
        OddsApiPoll,
        OddsApiQuotaState,
        SportsbookPropLatest,
        SportsbookPropQuote,
    )

    for model in (
        OddsApiQuotaState,
        SportsbookPropLatest,
        SportsbookPropQuote,
        OddsApiPoll,
    ):
        model.__table__.drop(connection, checkfirst=True)
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 63))


def _create_projection_collection_tables(connection: Connection) -> None:
    """Create the fenced projection collector lease and provider state."""

    from app.models.projection_archive import ProviderPoll
    from app.models.projection_collection import (
        ProjectionCollectionLease,
        ProjectionCollectionProviderState,
    )

    ProjectionCollectionLease.__table__.create(connection, checkfirst=True)
    ProjectionCollectionProviderState.__table__.create(connection, checkfirst=True)
    existing = {column["name"] for column in inspect(connection).get_columns(ProviderPoll.__tablename__)}
    if "duration_ms" not in existing:
        preparer = connection.dialect.identifier_preparer
        type_sql = "INTEGER"
        connection.execute(
            text(
                f"ALTER TABLE {preparer.quote(ProviderPoll.__tablename__)} "
                f"ADD COLUMN {preparer.quote('duration_ms')} {type_sql}"
            )
        )


def _v40_projection_poll_promoted_predicate(
    *,
    poll_ref: str,
    generation_ref: str,
    poll_table: str,
    generation_table: str,
) -> str:
    """Reconstruct whether one v40 poll crossed its temporal promotion fence."""

    return (
        f"({generation_ref}.source_poll_id = {poll_ref}.poll_id OR ("
        f"{poll_ref}.outcome = 'unchanged' "
        f"AND {poll_ref}.retrieved_at >= {generation_ref}.retrieved_at "
        "AND NOT EXISTS (SELECT 1 "
        f"FROM {poll_table} AS newer_poll "
        f"JOIN {generation_table} AS newer_generation "
        "ON newer_generation.generation_id = newer_poll.generation_id "
        f"WHERE newer_poll.provider = {poll_ref}.provider "
        f"AND newer_poll.season = {poll_ref}.season "
        f"AND newer_poll.query_key = {poll_ref}.query_key "
        "AND newer_generation.outcome IN ('advanced', 'rematerialized') "
        f"AND newer_poll.completed_at < {poll_ref}.completed_at "
        f"AND newer_poll.retrieved_at > {poll_ref}.retrieved_at)))"
    )


def _upgrade_projection_archive_transitions(connection: Connection) -> None:
    """Upgrade migration-40 projection tables for truthful poll transitions."""

    from app.models.projection_archive import (
        LatestPlayerProjection,
        ProjectionMaterializationGeneration,
        ProjectionObservation,
        ProviderPoll,
    )

    inspector = inspect(connection)
    poll_columns = {column["name"]: column for column in inspector.get_columns("projection_provider_polls")}
    latest_columns = {column["name"]: column for column in inspector.get_columns("latest_player_projections")}
    already_current = (
        {"failure_reason", "promoted"} <= set(poll_columns)
        and poll_columns["retrieved_at"]["nullable"]
        and poll_columns["generation_id"]["nullable"]
        and "confirmed_at" in latest_columns
        and not latest_columns["confirmed_at"]["nullable"]
    )
    if already_current:
        return

    if connection.dialect.name == "sqlite":
        _rebuild_projection_transition_tables_sqlite(
            connection,
            (
                ProviderPoll.__table__,
                ProjectionMaterializationGeneration.__table__,
                ProjectionObservation.__table__,
                LatestPlayerProjection.__table__,
            ),
        )
        return

    poll_name = connection.dialect.identifier_preparer.quote("projection_provider_polls")
    generation_name = connection.dialect.identifier_preparer.quote("projection_materialization_generations")
    latest_name = connection.dialect.identifier_preparer.quote("latest_player_projections")
    promotion_predicate = _v40_projection_poll_promoted_predicate(
        poll_ref="poll",
        generation_ref="generation",
        poll_table=poll_name,
        generation_table=generation_name,
    )
    if "failure_reason" not in poll_columns:
        connection.execute(text(f"ALTER TABLE {poll_name} ADD COLUMN failure_reason VARCHAR(64)"))
    if "promoted" not in poll_columns:
        connection.execute(
            text(f"ALTER TABLE {poll_name} ADD COLUMN promoted BOOLEAN NOT NULL DEFAULT FALSE")
        )
        connection.execute(
            text(
                f"UPDATE {poll_name} AS poll SET promoted = EXISTS ("
                f"SELECT 1 FROM {generation_name} AS generation "
                "WHERE generation.generation_id = poll.generation_id "
                "AND generation.outcome IN ('advanced', 'rematerialized') "
                f"AND {promotion_predicate})"
            )
        )
    connection.execute(text(f"ALTER TABLE {poll_name} ALTER COLUMN retrieved_at DROP NOT NULL"))
    connection.execute(text(f"ALTER TABLE {poll_name} ALTER COLUMN generation_id DROP NOT NULL"))
    if "confirmed_at" not in latest_columns:
        connection.execute(
            text(f"ALTER TABLE {latest_name} ADD COLUMN confirmed_at TIMESTAMP WITH TIME ZONE")
        )
        connection.execute(
            text(
                f"UPDATE {latest_name} AS latest SET confirmed_at = COALESCE (("
                f"SELECT MAX(poll.retrieved_at) FROM {poll_name} AS poll "
                f"JOIN {generation_name} AS generation "
                "ON generation.generation_id = poll.generation_id "
                "WHERE poll.generation_id = latest.generation_id "
                "AND generation.outcome IN ('advanced', 'rematerialized') "
                f"AND {promotion_predicate}"
                "), latest.observed_at)"
            )
        )
        connection.execute(text(f"ALTER TABLE {latest_name} ALTER COLUMN confirmed_at SET NOT NULL"))
    constraint_names = {
        constraint["name"]
        for constraint in inspect(connection).get_check_constraints("projection_provider_polls")
    }
    if "ck_projection_provider_poll_outcome" not in constraint_names:
        connection.execute(
            text(
                f"ALTER TABLE {poll_name} ADD CONSTRAINT ck_projection_provider_poll_outcome "
                "CHECK (outcome IN ('changed', 'partial', 'rematerialized', 'unchanged', 'failed'))"
            )
        )
    if "ck_projection_provider_poll_payload" not in constraint_names:
        connection.execute(
            text(
                f"ALTER TABLE {poll_name} ADD CONSTRAINT ck_projection_provider_poll_payload CHECK ("
                "(outcome = 'failed' AND promoted = FALSE AND snapshot_id IS NULL "
                "AND generation_id IS NULL AND retrieved_at IS NULL AND failure_reason IS NOT NULL) OR "
                "(outcome <> 'failed' AND snapshot_id IS NOT NULL AND generation_id IS NOT NULL "
                "AND retrieved_at IS NOT NULL AND failure_reason IS NULL))"
            )
        )


def _create_projection_closing_sets(connection: Connection) -> None:
    """Create the durable start fence and immutable closing membership tables."""

    from app.models.event_catalog import EventCatalogEntry
    from app.models.projection_archive import (
        ClosingProjectionMembership,
        ClosingProjectionSet,
    )

    event_table = EventCatalogEntry.__table__
    inspector = inspect(connection)
    event_columns = (
        {column["name"] for column in inspector.get_columns(event_table.name)}
        if inspector.has_table(event_table.name)
        else set()
    )
    if event_columns and "first_observed_started_at" not in event_columns:
        timestamp_type = "TIMESTAMP WITH TIME ZONE" if connection.dialect.name == "postgresql" else "DATETIME"
        preparer = connection.dialect.identifier_preparer
        connection.execute(
            text(
                f"ALTER TABLE {preparer.quote(event_table.name)} ADD COLUMN "
                f"{preparer.quote('first_observed_started_at')} {timestamp_type}"
            )
        )
    ClosingProjectionSet.__table__.create(connection, checkfirst=True)
    ClosingProjectionMembership.__table__.create(connection, checkfirst=True)


def _rebuild_projection_transition_tables_sqlite(
    connection: Connection,
    tables: tuple[Table, ...],
) -> None:
    """Rebuild the v40 FK-connected projection cluster on SQLite."""

    suffix = "__041"
    names = {table.name: f"{table.name}{suffix}" for table in tables}
    for table in tables:
        ddl = str(CreateTable(table).compile(dialect=connection.dialect))
        for original, temporary in sorted(names.items(), key=lambda item: len(item[0]), reverse=True):
            ddl = ddl.replace(original, temporary)
        connection.exec_driver_sql(ddl)

    inspector = inspect(connection)
    for table in tables:
        source_columns = {column["name"] for column in inspector.get_columns(table.name)}
        destinations = [column.name for column in table.columns]
        expressions = []
        for column in destinations:
            if column in source_columns:
                expressions.append(column)
            elif column == "confirmed_at":
                promotion_predicate = _v40_projection_poll_promoted_predicate(
                    poll_ref="poll",
                    generation_ref="generation",
                    poll_table="projection_provider_polls",
                    generation_table="projection_materialization_generations",
                )
                expressions.append(
                    "COALESCE((SELECT MAX(poll.retrieved_at) "
                    "FROM projection_provider_polls AS poll "
                    "JOIN projection_materialization_generations AS generation "
                    "ON generation.generation_id = poll.generation_id "
                    f"WHERE poll.generation_id = {table.name}.generation_id "
                    "AND generation.outcome IN ('advanced', 'rematerialized') "
                    f"AND {promotion_predicate}), "
                    "observed_at) AS confirmed_at"
                )
            elif column == "promoted":
                promotion_predicate = _v40_projection_poll_promoted_predicate(
                    poll_ref=table.name,
                    generation_ref="generation",
                    poll_table="projection_provider_polls",
                    generation_table="projection_materialization_generations",
                )
                expressions.append(
                    "CASE WHEN EXISTS (SELECT 1 "
                    "FROM projection_materialization_generations AS generation "
                    f"WHERE generation.generation_id = {table.name}.generation_id "
                    "AND generation.outcome IN ('advanced', 'rematerialized') "
                    f"AND {promotion_predicate}) "
                    "THEN 1 ELSE 0 END AS promoted"
                )
            elif column == "failure_reason":
                expressions.append("NULL AS failure_reason")
            elif column == "duration_ms":
                expressions.append("NULL AS duration_ms")
            elif column == "source_observation_id":
                expressions.append("observation_id AS source_observation_id")
            elif column == "source_ordinal":
                expressions.append("ordinal AS source_ordinal")
            elif column in {
                "athlete_provider_id",
                "event_provider_id",
                "statistic_provider_id",
                "statistic_provider_label",
            }:
                expressions.append(f"NULL AS {column}")
            elif column == "resolution_state":
                expressions.append(
                    "CASE WHEN canonical_player_id IS NULL "
                    "OR canonical_player_name IS NULL "
                    "OR canonical_game_id IS NULL "
                    "OR canonical_statistic_id IS NULL "
                    "THEN 'unresolved' ELSE 'resolved' END AS resolution_state"
                )
            elif column == "unresolved_identities":
                expressions.append("'' AS unresolved_identities")
            elif column == "price_kind":
                expressions.append("'unpriced' AS price_kind")
            elif column == "price_value":
                expressions.append("NULL AS price_value")
            elif column == "price_scope":
                expressions.append("'selection' AS price_scope")
            elif column == "is_replay":
                expressions.append("0 AS is_replay")
            elif column in {"line_value", "over_price", "under_price"}:
                expressions.append(f"NULL AS {column}")
            else:
                raise RuntimeError(f"migration 041 cannot backfill projection column {column}")
        connection.exec_driver_sql(
            f"INSERT INTO {names[table.name]} ({', '.join(destinations)}) "
            f"SELECT {', '.join(expressions)} FROM {table.name}"
        )

    for table in reversed(tables):
        connection.exec_driver_sql(f"DROP TABLE {table.name}")
    for table in tables:
        connection.exec_driver_sql(f"ALTER TABLE {names[table.name]} RENAME TO {table.name}")
    for table in tables:
        for index in table.indexes:
            connection.exec_driver_sql(str(CreateIndex(index).compile(dialect=connection.dialect)))
    violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    if violations:
        raise RuntimeError("migration 041 left invalid projection foreign keys")


def _projection_source_poll_is_unique(connection: Connection) -> bool:
    """Return whether old projection generations forbid replay generations."""

    if connection.dialect.name == "sqlite":
        indexes = (
            connection.exec_driver_sql("PRAGMA index_list('projection_materialization_generations')")
            .mappings()
            .all()
        )
        for index in indexes:
            if not index["unique"]:
                continue
            columns = connection.exec_driver_sql(f"PRAGMA index_info('{index['name']}')").mappings().all()
            if [column["name"] for column in columns] == ["source_poll_id"]:
                return True
        return False
    return any(
        tuple(constraint.get("column_names") or ()) == ("source_poll_id",)
        for constraint in inspect(connection).get_unique_constraints("projection_materialization_generations")
    )


def _upgrade_projection_mapping_replay(connection: Connection) -> None:
    """Add typed identity evidence and permit generations to reuse one poll."""

    from app.models.projection_archive import (
        LatestPlayerProjection,
        ProjectionArchiveScopeLock,
        ProjectionMaterializationGeneration,
        ProjectionObservation,
        ProviderPoll,
    )

    generation_name = connection.dialect.identifier_preparer.quote(
        ProjectionMaterializationGeneration.__tablename__
    )
    generation_columns = {
        column["name"]
        for column in inspect(connection).get_columns(ProjectionMaterializationGeneration.__tablename__)
    }
    if "is_replay" not in generation_columns:
        boolean_type = Boolean().compile(dialect=connection.dialect)
        default = "FALSE" if connection.dialect.name == "postgresql" else "0"
        connection.execute(
            text(
                f"ALTER TABLE {generation_name} ADD COLUMN is_replay "
                f"{boolean_type} NOT NULL DEFAULT {default}"
            )
        )

    lock_name = connection.dialect.identifier_preparer.quote(ProjectionArchiveScopeLock.__tablename__)
    lock_columns = {
        column["name"] for column in inspect(connection).get_columns(ProjectionArchiveScopeLock.__tablename__)
    }
    if "active_generation_id" not in lock_columns:
        connection.execute(text(f"ALTER TABLE {lock_name} ADD COLUMN active_generation_id VARCHAR(72)"))
    if "mapping_replayed_at" not in lock_columns:
        timestamp_type = DateTime(timezone=True).compile(dialect=connection.dialect)
        connection.execute(text(f"ALTER TABLE {lock_name} ADD COLUMN mapping_replayed_at {timestamp_type}"))
    if "mapping_replayed_retrieved_at" not in lock_columns:
        timestamp_type = DateTime(timezone=True).compile(dialect=connection.dialect)
        connection.execute(
            text(f"ALTER TABLE {lock_name} ADD COLUMN mapping_replayed_retrieved_at {timestamp_type}")
        )

    observation_name = connection.dialect.identifier_preparer.quote(ProjectionObservation.__tablename__)
    observation_columns = {
        column["name"] for column in inspect(connection).get_columns(ProjectionObservation.__tablename__)
    }
    additions = (
        ("source_observation_id", "VARCHAR(72) NOT NULL DEFAULT ''"),
        ("source_ordinal", "INTEGER NOT NULL DEFAULT 0"),
        ("athlete_provider_id", "VARCHAR(255)"),
        ("event_provider_id", "VARCHAR(255)"),
        ("statistic_provider_id", "VARCHAR(255)"),
        ("statistic_provider_label", "VARCHAR(255)"),
        ("resolution_state", "VARCHAR(32) NOT NULL DEFAULT 'resolved'"),
        ("unresolved_identities", "VARCHAR(64) NOT NULL DEFAULT ''"),
    )
    for name, definition in additions:
        if name not in observation_columns:
            connection.execute(text(f"ALTER TABLE {observation_name} ADD COLUMN {name} {definition}"))

    connection.execute(
        text(f"UPDATE {observation_name} SET source_ordinal = ordinal " "WHERE source_observation_id = ''")
    )
    connection.execute(
        text(
            f"UPDATE {observation_name} SET source_observation_id = observation_id "
            "WHERE source_observation_id = ''"
        )
    )

    connection.execute(
        text(
            f"UPDATE {observation_name} SET resolution_state = CASE "
            "WHEN canonical_player_id IS NULL OR canonical_player_name IS NULL "
            "OR canonical_game_id IS NULL OR canonical_statistic_id IS NULL "
            "THEN 'unresolved' ELSE 'resolved' END, "
            "unresolved_identities = CASE "
            "WHEN (canonical_player_id IS NULL OR canonical_player_name IS NULL) "
            "AND canonical_game_id IS NULL AND canonical_statistic_id IS NULL "
            "THEN 'athlete,event,statistic' "
            "WHEN (canonical_player_id IS NULL OR canonical_player_name IS NULL) "
            "AND canonical_game_id IS NULL THEN 'athlete,event' "
            "WHEN (canonical_player_id IS NULL OR canonical_player_name IS NULL) "
            "AND canonical_statistic_id IS NULL THEN 'athlete,statistic' "
            "WHEN canonical_game_id IS NULL AND canonical_statistic_id IS NULL "
            "THEN 'event,statistic' "
            "WHEN canonical_player_id IS NULL OR canonical_player_name IS NULL "
            "THEN 'athlete' "
            "WHEN canonical_game_id IS NULL THEN 'event' "
            "WHEN canonical_statistic_id IS NULL THEN 'statistic' ELSE '' END"
        )
    )

    snapshot_rows = connection.execute(
        text("SELECT snapshot_id, evidence_document " "FROM projection_provider_snapshots")
    ).mappings()
    for snapshot in snapshot_rows:
        try:
            markets = json.loads(snapshot["evidence_document"])["markets"]
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(markets, list):
            continue
        for ordinal, market in enumerate(markets):
            if not isinstance(market, dict):
                continue
            athlete = market.get("athlete") or {}
            event = market.get("event") or {}
            statistic = market.get("statistic") or {}
            values = {
                "athlete_provider_id": athlete.get("provider_id"),
                "event_provider_id": event.get("provider_id"),
                "statistic_provider_id": statistic.get("provider_id"),
                "statistic_provider_label": statistic.get("label"),
            }
            connection.execute(
                text(
                    f"UPDATE {observation_name} SET "
                    "athlete_provider_id = :athlete_provider_id, "
                    "event_provider_id = :event_provider_id, "
                    "statistic_provider_id = :statistic_provider_id, "
                    "statistic_provider_label = :statistic_provider_label "
                    "WHERE snapshot_id = :snapshot_id AND ordinal = :ordinal"
                ),
                {**values, "snapshot_id": snapshot["snapshot_id"], "ordinal": ordinal},
            )

    replay_index_names = {
        "ix_projection_observations_provider_athlete",
        "ix_projection_observations_provider_event",
        "ix_projection_observations_provider_statistic_id",
        "ix_projection_observations_provider_statistic_label",
        "ix_projection_observations_provider_statistic_label_lower",
        "ix_projection_observations_snapshot_id",
    }
    if connection.dialect.name == "sqlite":
        existing_indexes = {
            row[1] for row in connection.exec_driver_sql("PRAGMA index_list('projection_observations')")
        }
    else:
        existing_indexes = {
            index["name"] for index in inspect(connection).get_indexes(ProjectionObservation.__tablename__)
        }
    if "ix_projection_observations_source_identity" in existing_indexes:
        index_name = connection.dialect.identifier_preparer.quote(
            "ix_projection_observations_source_identity"
        )
        connection.execute(text(f"DROP INDEX {index_name}"))
    for index in ProjectionObservation.__table__.indexes:
        if index.name in replay_index_names:
            ddl = str(CreateIndex(index).compile(dialect=connection.dialect))
            connection.exec_driver_sql(ddl.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))

    if not _projection_source_poll_is_unique(connection):
        return
    if connection.dialect.name == "sqlite":
        _rebuild_projection_transition_tables_sqlite(
            connection,
            (
                # The helper preserves the foreign-key-connected cluster while
                # using the current model, whose generation source poll is not
                # unique after this migration.
                ProviderPoll.__table__,
                ProjectionMaterializationGeneration.__table__,
                ProjectionObservation.__table__,
                LatestPlayerProjection.__table__,
            ),
        )
        return
    for constraint in inspect(connection).get_unique_constraints(
        ProjectionMaterializationGeneration.__tablename__
    ):
        if tuple(constraint.get("column_names") or ()) != ("source_poll_id",):
            continue
        constraint_name = constraint.get("name")
        if not constraint_name:
            raise RuntimeError("projection generation source poll uniqueness has no constraint name")
        name = connection.dialect.identifier_preparer.quote(constraint_name)
        connection.execute(text(f"ALTER TABLE {generation_name} DROP CONSTRAINT {name}"))


def _bind_manifests_to_event_catalog_publications(
    connection: Connection,
) -> None:
    """Bind each manifest to the exact immutable Event Catalog it validated."""

    from app.models.collection_control import CatalogPublication, CollectionManifest

    preparer = connection.dialect.identifier_preparer
    table_name = preparer.quote(CollectionManifest.__tablename__)
    columns = {column["name"] for column in inspect(connection).get_columns(CollectionManifest.__tablename__)}
    if "event_catalog_publication_id" not in columns:
        connection.execute(
            text(
                f"ALTER TABLE {table_name} ADD COLUMN "
                "event_catalog_publication_id VARCHAR(36) REFERENCES "
                "collection_catalog_publications(publication_id) ON DELETE RESTRICT"
            )
        )
    if "event_catalog_checksum" not in columns:
        connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN " "event_catalog_checksum VARCHAR(64)"))

    manifest_table = CollectionManifest.__table__
    catalog_table = CatalogPublication.__table__
    manifests = connection.execute(
        select(
            manifest_table.c.manifest_id,
            manifest_table.c.season,
            manifest_table.c.cutoff,
            manifest_table.c.created_at,
            manifest_table.c.event_catalog_publication_id,
        )
    ).mappings()
    for manifest in manifests:
        if manifest["event_catalog_publication_id"]:
            continue
        catalogs = list(
            connection.execute(
                select(
                    catalog_table.c.publication_id,
                    catalog_table.c.checksum,
                    catalog_table.c.published_at,
                )
                .where(
                    catalog_table.c.season == manifest["season"],
                    catalog_table.c.catalog_type == "event",
                    catalog_table.c.cutoff == manifest["cutoff"],
                    catalog_table.c.complete.is_(True),
                )
                .order_by(catalog_table.c.published_at.desc())
            ).mappings()
        )
        eligible = [catalog for catalog in catalogs if catalog["published_at"] <= manifest["created_at"]]
        if len(eligible) != 1:
            # Ambiguous legacy rows stay explicitly unbound and therefore
            # fail closed in governance reads.
            continue
        catalog = eligible[0]
        connection.execute(
            manifest_table.update()
            .where(manifest_table.c.manifest_id == manifest["manifest_id"])
            .values(
                event_catalog_publication_id=catalog["publication_id"],
                event_catalog_checksum=catalog["checksum"],
            )
        )


def _bind_publication_versions_to_manifest_authority(
    connection: Connection,
) -> None:
    """Bind governed versions to one unambiguous manifest/catalog authority."""

    from app.domain.team_matchup_taxonomy import NBA_PUBLICATION_STREAM_KEYS
    from app.models.collection_control import (
        CatalogPublication,
        CollectionManifest,
        CollectionObservation,
        PublicationObservation,
        PublicationVersion,
    )

    preparer = connection.dialect.identifier_preparer
    table_name = preparer.quote(PublicationVersion.__tablename__)
    columns = {column["name"] for column in inspect(connection).get_columns(PublicationVersion.__tablename__)}
    additions = (
        (
            "manifest_id",
            "VARCHAR(36) REFERENCES collection_manifests(manifest_id) " "ON DELETE RESTRICT",
        ),
        (
            "event_catalog_publication_id",
            "VARCHAR(36) REFERENCES " "collection_catalog_publications(publication_id) ON DELETE RESTRICT",
        ),
        ("event_catalog_checksum", "VARCHAR(64)"),
    )
    for column_name, definition in additions:
        if column_name not in columns:
            connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN " f"{column_name} {definition}"))

    version_table = PublicationVersion.__table__
    manifest_table = CollectionManifest.__table__
    catalog_table = CatalogPublication.__table__

    def normalized_cutoff(value):
        if isinstance(value, str):
            value = PythonDateTime.fromisoformat(value.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    versions = connection.execute(
        select(
            version_table.c.publication_id,
            version_table.c.season,
            version_table.c.cutoff,
            version_table.c.manifest_id,
            version_table.c.stream_key,
        )
    ).mappings()
    for version in versions:
        if version["manifest_id"] or version["stream_key"] not in NBA_PUBLICATION_STREAM_KEYS:
            continue
        manifests = list(
            connection.execute(
                select(
                    manifest_table.c.manifest_id,
                    manifest_table.c.cutoff,
                    manifest_table.c.scopes,
                    manifest_table.c.accepted_versions,
                    manifest_table.c.event_catalog_publication_id,
                    manifest_table.c.event_catalog_checksum,
                ).where(
                    manifest_table.c.season == version["season"],
                )
            ).mappings()
        )
        try:
            manifests = [
                manifest
                for manifest in manifests
                if (
                    normalized_cutoff(manifest["cutoff"]) == normalized_cutoff(version["cutoff"])
                    and "canonical_game_ledger" in set(json.loads(manifest["scopes"]))
                    and 1 in set(json.loads(manifest["accepted_versions"]))
                )
            ]
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if len(manifests) != 1:
            continue
        manifest = manifests[0]
        if not manifest["event_catalog_publication_id"] or not manifest["event_catalog_checksum"]:
            continue
        catalogs = list(
            connection.execute(
                select(
                    catalog_table.c.publication_id,
                    catalog_table.c.cutoff,
                    catalog_table.c.checksum,
                ).where(
                    catalog_table.c.season == version["season"],
                    catalog_table.c.catalog_type == "event",
                    catalog_table.c.complete.is_(True),
                )
            ).mappings()
        )
        catalogs = [
            catalog
            for catalog in catalogs
            if normalized_cutoff(catalog["cutoff"]) == normalized_cutoff(version["cutoff"])
        ]
        if (
            len(catalogs) != 1
            or catalogs[0]["publication_id"] != manifest["event_catalog_publication_id"]
            or catalogs[0]["checksum"] != manifest["event_catalog_checksum"]
        ):
            continue
        catalog = catalogs[0]
        provenance_manifest_ids = set(
            connection.scalars(
                select(CollectionObservation.manifest_id)
                .select_from(
                    PublicationObservation.__table__.join(
                        CollectionObservation.__table__,
                        PublicationObservation.observation_id == CollectionObservation.observation_id,
                    )
                )
                .where(PublicationObservation.publication_id == version["publication_id"])
            )
        )
        if provenance_manifest_ids and provenance_manifest_ids != {manifest["manifest_id"]}:
            continue
        connection.execute(
            version_table.update()
            .where(version_table.c.publication_id == version["publication_id"])
            .values(
                manifest_id=manifest["manifest_id"],
                event_catalog_publication_id=catalog["publication_id"],
                event_catalog_checksum=catalog["checksum"],
            )
        )


def _add_projection_observation_prices(connection: Connection) -> None:
    """Add the canonical comparable price triple to archived observations.

    The columns are additive and defaulted, so every row archived before this
    migration reads as ``unpriced``: the price a provider published was never
    recorded in these columns.  This backfill deliberately does not read the
    referenced source document -- a per-row parse of every archived document
    is out of scope for a schema migration -- so the true price stays recoverable
    from that document, which is exactly what the mapping-replay path does when
    it recomputes targetability.  The source document each row points at is
    untouched, so its checksum keeps the meaning it was written with.
    """

    from app.models.projection_archive import ProjectionObservation

    table = connection.dialect.identifier_preparer.quote(ProjectionObservation.__tablename__)
    existing = {
        column["name"] for column in inspect(connection).get_columns(ProjectionObservation.__tablename__)
    }
    additions = (
        ("price_kind", "VARCHAR(16) NOT NULL DEFAULT 'unpriced'"),
        ("price_value", "VARCHAR(260)"),
        ("price_scope", "VARCHAR(16) NOT NULL DEFAULT 'selection'"),
    )
    for column, definition in additions:
        if column in existing:
            continue
        connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {definition}"))


def _create_saved_filter_sets_table(connection: Connection) -> None:
    """Create account-private saved Log Workspace filter sets (#194).

    The table carries its own indexes: a newest-first listing index and a
    per-account functional unique index on ``lower(name)``.  Both SQLite and
    PostgreSQL support the expression index, so no dialect branch is needed.
    """
    from app.models.saved_filter_set import SavedFilterSet

    SavedFilterSet.__table__.create(connection, checkfirst=True)


def _create_user_attributions_table(connection: Connection) -> None:
    """Create the write-once first-touch attribution table (crf04/statsplus#203).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  A database stopped before ``users`` existed gets it first, so the
    foreign key has a target.
    """
    from app.models.user import User
    from app.models.user_attribution import UserAttribution

    User.__table__.create(connection, checkfirst=True)
    UserAttribution.__table__.create(connection, checkfirst=True)


def _create_rotation_tables(connection: Connection) -> None:
    """Create the stored LiveData rotation tables (crf04/statsplus#223).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  Parents are created before the tables that reference them.
    """
    from app.models.rotation import (
        RotationAttempt,
        RotationGame,
        RotationPlayerGame,
        RotationStint,
    )

    for model in (RotationGame, RotationPlayerGame, RotationStint, RotationAttempt):
        model.__table__.create(connection, checkfirst=True)


def _create_lineup_segment_tables(connection: Connection) -> None:
    """Create the on/off lineup segment tables (crf04/statsplus#410).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  Nothing is backfilled: ``scripts/lineup_segment_backfill.py`` fills a
    season and records its coverage, and until then the season keeps the PBP
    Stats on/off path.
    """
    from app.models.lineup_segments import (
        LineupRosterSlot,
        LineupSegmentGame,
        LineupSegmentPlayer,
        LineupSegmentSeason,
    )

    for model in (LineupRosterSlot, LineupSegmentGame, LineupSegmentPlayer, LineupSegmentSeason):
        model.__table__.create(connection, checkfirst=True)


def downgrade_lineup_segments(connection: Connection) -> None:
    """Reverse ``084_lineup_segments``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change is
    provably reversible: it drops only the four lineup segment tables.
    """
    from app.models.lineup_segments import (
        LineupRosterSlot,
        LineupSegmentGame,
        LineupSegmentPlayer,
        LineupSegmentSeason,
    )

    for model in (LineupSegmentSeason, LineupSegmentPlayer, LineupSegmentGame, LineupRosterSlot):
        model.__table__.drop(connection, checkfirst=True)
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 84))


def _create_player_game_tracking_table(connection: Connection) -> None:
    """Create the player-tracking table (crf04/statsplus-backend#604).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  Nothing is backfilled; ``scripts/tracking_refresh.py`` fills a season.
    """
    from app.models.player_tracking import PlayerGameTracking, PlayerTrackingAttempt

    for model in (PlayerGameTracking, PlayerTrackingAttempt):
        model.__table__.create(connection, checkfirst=True)


def _create_player_season_stats_table(connection: Connection) -> None:
    """Create the season player stats table (crf04/statsplus-backend#509).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  Nothing is backfilled; ``scripts/load_player_season_stats.py`` fills
    a season on request.
    """
    from app.models.player_season_stats import PlayerSeasonStats

    PlayerSeasonStats.__table__.create(connection, checkfirst=True)


def downgrade_player_season_stats(connection: Connection) -> None:
    """Reverse ``074_player_season_stats``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change is
    provably reversible: it drops only the season player stats table.
    """
    from app.models.player_season_stats import PlayerSeasonStats

    PlayerSeasonStats.__table__.drop(connection, checkfirst=True)
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 74))


def _create_closing_line_tables(connection: Connection) -> None:
    """Create the closing-line store, its purchase ledger and spend log (#433).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.
    """

    from app.models.closing_lines import (
        ClosingLine,
        ClosingLinePurchase,
        ClosingLineSpend,
    )

    for model in (ClosingLine, ClosingLinePurchase, ClosingLineSpend):
        model.__table__.create(connection, checkfirst=True)


def downgrade_closing_lines(connection: Connection) -> None:
    """Reverse ``067_closing_lines``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change is
    provably reversible: it drops only the three tables the migration made.
    """

    from app.models.closing_lines import (
        ClosingLine,
        ClosingLinePurchase,
        ClosingLineSpend,
    )

    for model in (ClosingLineSpend, ClosingLinePurchase, ClosingLine):
        model.__table__.drop(connection, checkfirst=True)
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 67))


def _create_research_activity_tables(connection: Connection) -> None:
    """Create the per-account research tally and the cohort tags (crf04/statsplus#213).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  A database stopped before ``users`` existed gets it first, so the
    foreign keys have a target.
    """
    from app.models.research_activity import AccountCohort, ResearchActivityDay
    from app.models.user import User

    User.__table__.create(connection, checkfirst=True)
    ResearchActivityDay.__table__.create(connection, checkfirst=True)
    AccountCohort.__table__.create(connection, checkfirst=True)


def _create_usage_events_table(connection: Connection) -> None:
    """Create the usage events table (crf04/statsplus#261).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  A database stopped before ``users`` existed gets it first, so the
    foreign key has a target.  History starts here; nothing is backfilled.
    """
    from app.models.usage_event import UsageEvent
    from app.models.user import User

    User.__table__.create(connection, checkfirst=True)
    UsageEvent.__table__.create(connection, checkfirst=True)


def downgrade_usage_events(connection: Connection) -> None:
    """Reverse ``073_usage_events``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change is
    provably reversible: it drops only the usage events table.
    """
    from app.models.usage_event import UsageEvent

    UsageEvent.__table__.drop(connection, checkfirst=True)
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 73))


def _create_reports_table(connection: Connection) -> None:
    """Create the published reports table (crf04/statsplus#342).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  A database stopped before ``users`` existed gets it first, so the
    foreign key has a target.
    """
    from app.models.report import Report
    from app.models.user import User

    User.__table__.create(connection, checkfirst=True)
    Report.__table__.create(connection, checkfirst=True)


def downgrade_reports(connection: Connection) -> None:
    """Reverse ``076_create_reports``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change is
    provably reversible: it drops only the reports table.
    """
    from app.models.report import Report

    Report.__table__.drop(connection, checkfirst=True)
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 76))


def _add_user_public_handle(connection: Connection) -> None:
    """Add the nullable ``users.public_handle`` report author label (#342).

    Rerun-safe: the column is added only when missing; a fresh database already
    has it from the model-created ``users`` table.  Every existing row is null,
    so no report shows an author until an admin sets a handle.
    """
    from app.models.user import PUBLIC_HANDLE_MAX_LENGTH, User

    User.__table__.create(connection, checkfirst=True)
    existing = {column["name"] for column in inspect(connection).get_columns("users")}
    if "public_handle" not in existing:
        connection.execute(
            text(f"ALTER TABLE users ADD COLUMN public_handle VARCHAR({PUBLIC_HANDLE_MAX_LENGTH})")
        )


def downgrade_user_public_handle(connection: Connection) -> None:
    """Reverse ``077_user_public_handle``; also forgets its migration record."""

    existing = {column["name"] for column in inspect(connection).get_columns("users")}
    if "public_handle" in existing:
        # SQLite cannot drop an indexed column; 080's unique index goes first.
        connection.execute(text("DROP INDEX IF EXISTS uq_users_public_handle"))
        connection.execute(text("ALTER TABLE users DROP COLUMN public_handle"))
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 77))


_RESEARCH_FEED_COLUMNS = ("listed_at", "featured_at", "covers")


def _add_research_feed(connection: Connection) -> None:
    """Listing, Featured and unique handles for the Research feed (crf04/statsplus#372).

    Adds the nullable ``reports.listed_at``, ``featured_at`` and ``covers``,
    so every existing report stays unlisted and unfeatured; the feed index; the
    ``report_listings`` table the listing cap counts; and a case-insensitive
    unique index on ``users.public_handle``.

    Existing handles are normalised first, as the app now stores them:
    surrounding space and one leading ``@`` dropped and lowercased, so
    ``@bighatprops`` becomes ``bighatprops``.  A handle that is then not 3-20
    of ``a-z0-9_``, or two that become the same, stop the migration with an
    error naming the accounts, and nothing is changed: an admin must fix the
    rows first.  Rerun-safe: each step looks at the current schema first, and
    already normalised handles are left alone.
    """

    from app.models.report import Report, ReportListing
    from app.models.user import User, normalize_public_handle

    # Checked before any DDL: SQLite commits DDL as it goes, so a refusal
    # after it would leave the schema half changed.
    User.__table__.create(connection, checkfirst=True)
    handles = connection.execute(
        text("SELECT firebase_uid, public_handle FROM users WHERE public_handle IS NOT NULL")
    ).all()
    invalid = sorted(uid for uid, handle in handles if normalize_public_handle(handle) is None)
    if invalid:
        raise ValueError(
            "080_research_feed: users.public_handle cannot be normalised to 3-20 of a-z0-9_ for "
            f"firebase_uid {', '.join(invalid)}; fix or clear them, then rerun."
        )
    owners: dict[str, list[str]] = {}
    for uid, handle in handles:
        owners.setdefault(normalize_public_handle(handle), []).append(uid)
    collisions = sorted(
        f"{handle} ({', '.join(sorted(uids))})" for handle, uids in owners.items() if len(uids) > 1
    )
    if collisions:
        raise ValueError(
            "080_research_feed: users.public_handle values collide once normalised: "
            f"{'; '.join(collisions)}; change all but one, then rerun."
        )
    Report.__table__.create(connection, checkfirst=True)
    ReportListing.__table__.create(connection, checkfirst=True)

    existing = {column["name"] for column in inspect(connection).get_columns("reports")}
    for name in _RESEARCH_FEED_COLUMNS:
        if name not in existing:
            column = Report.__table__.c[name]
            connection.execute(
                text(
                    f"ALTER TABLE reports ADD COLUMN {name} {column.type.compile(dialect=connection.dialect)}"
                )
            )
    for index in Report.__table__.indexes:
        # ``IF NOT EXISTS`` on a rerun: SQLite cannot reflect the users expression index.
        connection.execute(CreateIndex(index, if_not_exists=True))

    for uid, handle in handles:
        normalized = normalize_public_handle(handle)
        if normalized != handle:
            connection.execute(
                text("UPDATE users SET public_handle = :handle WHERE firebase_uid = :uid"),
                {"handle": normalized, "uid": uid},
            )
    for index in User.__table__.indexes:
        if index.name == "uq_users_public_handle":
            connection.execute(CreateIndex(index, if_not_exists=True))


def downgrade_research_feed(connection: Connection) -> None:
    """Reverse ``080_research_feed``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change is
    provably reversible: it drops the two indexes, ``report_listings`` and the
    three report columns.  Normalised handles stay normalised.
    """
    from app.models.report import ReportListing

    connection.execute(text("DROP INDEX IF EXISTS uq_users_public_handle"))
    connection.execute(text("DROP INDEX IF EXISTS idx_reports_feed"))
    ReportListing.__table__.drop(connection, checkfirst=True)
    if inspect(connection).has_table("reports"):
        existing = {column["name"] for column in inspect(connection).get_columns("reports")}
        for name in _RESEARCH_FEED_COLUMNS:
            if name in existing:
                connection.execute(text(f"ALTER TABLE reports DROP COLUMN {name}"))
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 80))


_REPORT_EDITS_COLUMNS = ("notes", "edited_at", "edits")


def _add_report_edits(connection: Connection) -> None:
    """Author edits of a published report (crf04/statsplus#377).

    Adds the nullable ``reports.notes``, ``edited_at`` and ``edits``, so every
    existing report reads as published, with no notes and never edited.  The
    published ``document`` and ``calls`` are left alone.  Rerun-safe: a column
    is added only when missing, and a fresh database already has all three
    from the model-created table.
    """
    from app.models.report import Report

    Report.__table__.create(connection, checkfirst=True)
    existing = {column["name"] for column in inspect(connection).get_columns("reports")}
    for name in _REPORT_EDITS_COLUMNS:
        if name not in existing:
            column = Report.__table__.c[name]
            connection.execute(
                text(
                    f"ALTER TABLE reports ADD COLUMN {name} {column.type.compile(dialect=connection.dialect)}"
                )
            )


def downgrade_report_edits(connection: Connection) -> None:
    """Reverse ``081_report_edits``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change is
    provably reversible: it drops only the three columns, which loses saved
    edits and notes but never a published report.
    """
    if inspect(connection).has_table("reports"):
        existing = {column["name"] for column in inspect(connection).get_columns("reports")}
        for name in _REPORT_EDITS_COLUMNS:
            if name in existing:
                connection.execute(text(f"ALTER TABLE reports DROP COLUMN {name}"))
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 81))


def _add_report_origin(connection: Connection) -> None:
    """Record who wrote each report (crf04/statsplus#382).

    Adds ``reports.origin``, NOT NULL with default ``assistant`` and a CHECK
    admitting only ``assistant`` and ``builder``, so every existing report,
    all published by an assistant, becomes ``assistant``.  Rerun-safe: the
    column is added only when missing, and a fresh database already has it
    from the model-created table.
    """
    from app.models.report import REPORT_ORIGIN_CHECK, REPORT_ORIGIN_MAX_LENGTH, Report
    from app.models.user import User

    User.__table__.create(connection, checkfirst=True)
    Report.__table__.create(connection, checkfirst=True)
    existing = {column["name"] for column in inspect(connection).get_columns("reports")}
    if "origin" not in existing:
        connection.execute(
            text(
                f"ALTER TABLE reports ADD COLUMN origin VARCHAR({REPORT_ORIGIN_MAX_LENGTH}) "
                f"NOT NULL DEFAULT 'assistant' CONSTRAINT ck_reports_origin CHECK ({REPORT_ORIGIN_CHECK})"
            )
        )


def downgrade_report_origin(connection: Connection) -> None:
    """Reverse ``082_report_origin``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change is
    provably reversible: it drops only the column, which forgets which reports
    the Report Builder wrote.
    """
    if inspect(connection).has_table("reports"):
        existing = {column["name"] for column in inspect(connection).get_columns("reports")}
        if "origin" in existing:
            connection.execute(text("ALTER TABLE reports DROP COLUMN origin"))
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 82))


def _admit_report_published_usage_event(connection: Connection) -> None:
    """Let ``usage_events`` record the ``report_published`` web action (crf04/statsplus#382).

    ``ck_usage_events_name`` enumerates the event names, so a table created
    before this one rejects its rows.  PostgreSQL swaps the constraint in
    place; SQLite cannot alter a CHECK, so it rebuilds the table from the
    current model.  Rerun-safe: the PostgreSQL swap is a drop-if-exists plus
    add, and a SQLite table whose definition already names the event is left
    alone.
    """
    from sqlalchemy import CheckConstraint

    from app.models.usage_event import EVENT_REPORT_PUBLISHED, UsageEvent
    from app.models.user import User

    table = UsageEvent.__table__
    User.__table__.create(connection, checkfirst=True)
    if not inspect(connection).has_table(table.name):
        table.create(connection)
        return
    if connection.dialect.name == "sqlite":
        current_sql = _sqlite_table_sql(connection, table.name)
        if EVENT_REPORT_PUBLISHED not in current_sql:
            _rebuild_sqlite_usage_events(connection, table)
        return
    [constraint] = [
        constraint
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint) and constraint.name == "ck_usage_events_name"
    ]
    connection.execute(text("ALTER TABLE usage_events DROP CONSTRAINT IF EXISTS ck_usage_events_name"))
    # NOT VALID skips the scan: every stored row passed the narrower CHECK.
    connection.execute(
        text(
            "ALTER TABLE usage_events ADD CONSTRAINT ck_usage_events_name "
            f"CHECK ({constraint.sqltext}) NOT VALID"
        )
    )


def _rebuild_sqlite_usage_events(connection: Connection, table) -> None:
    """Rebuild ``usage_events`` from the model in one transaction, keeping every row and id.

    The renamed table keeps its indexes' names, so they are dropped before the
    model's are created.
    """
    driver = connection.connection.driver_connection
    if not getattr(driver, "in_transaction", True):
        connection.exec_driver_sql("BEGIN")
    connection.execute(text("ALTER TABLE usage_events RENAME TO usage_events__083"))
    for index in table.indexes:
        connection.execute(text(f"DROP INDEX IF EXISTS {index.name}"))
    table.create(connection)
    columns = ", ".join(column.name for column in table.columns)
    connection.execute(text(f"INSERT INTO usage_events ({columns}) SELECT {columns} FROM usage_events__083"))
    connection.execute(text("DROP TABLE usage_events__083"))


def _rebuild_sqlite_target_qualifiers(connection: Connection) -> None:
    """Rebuild ``target_qualifiers`` on SQLite so its Diet columns may be null.

    SQLite cannot drop a NOT NULL.  The rename, create, copy and drop run in one
    explicit transaction, so an interruption leaves the original table.  A
    ``target_qualifiers__079`` left by an interrupted run is reconciled on
    retry: its rows are copied into the current table, ignoring any already
    there, and it is dropped.  Every step is therefore safe to repeat.
    """

    from app.models.target import TargetQualifier

    table = TargetQualifier.__table__
    preparer = connection.dialect.identifier_preparer
    quoted = preparer.quote(table.name)
    leftover_name = f"{table.name}__079"
    legacy = preparer.quote(leftover_name)
    leftover_sql = _sqlite_table_sql(connection, leftover_name)
    driver = connection.connection.driver_connection
    if not getattr(driver, "in_transaction", True):
        connection.exec_driver_sql("BEGIN")
    if leftover_sql is None:
        # The index travels with the renamed table, so it is dropped first and
        # the create below makes it again under its own name.
        connection.execute(text("DROP INDEX IF EXISTS idx_target_qualifiers_target"))
        connection.execute(text(f"ALTER TABLE {quoted} RENAME TO {legacy}"))
    table.create(connection, checkfirst=True)
    shared = [
        column["name"]
        for column in inspect(connection).get_columns(leftover_name)
        if column["name"] in table.columns
    ]
    columns = ", ".join(preparer.quote(name) for name in shared)
    connection.execute(text(f"INSERT OR IGNORE INTO {quoted} ({columns}) SELECT {columns} FROM {legacy}"))
    connection.execute(text(f"DROP TABLE {legacy}"))


def _add_position_qualifiers(connection: Connection) -> None:
    """Store a player's Position and the Position and Average Qualifiers (#607).

    ``athlete_catalog.position`` is the Guard/Wing/Big group mapped from
    NBA.com's listed position, null until a refresh writes it.  The
    ``target_qualifiers`` Diet columns (slice, comparator, threshold) become
    nullable because a Position Qualifier has none of them and an Average
    Qualifier has no slice, and two columns are added: ``average_stat`` and
    ``position_groups``.  Existing rows keep every value.

    Rerun-safe: each step looks at the current schema first, and a fresh
    database already has the final shape from its model-created tables.
    """

    from app.models.athlete_catalog import AthleteCatalog
    from app.models.target import Target, TargetQualifier

    AthleteCatalog.__table__.create(connection, checkfirst=True)
    Target.__table__.create(connection, checkfirst=True)
    if connection.dialect.name == "sqlite" and _sqlite_table_sql(connection, "target_qualifiers__079"):
        # An interrupted rebuild: finish it before anything else creates the
        # current table empty beside the leftover's rows.
        _rebuild_sqlite_target_qualifiers(connection)
    TargetQualifier.__table__.create(connection, checkfirst=True)
    preparer = connection.dialect.identifier_preparer

    catalog_columns = {column["name"] for column in inspect(connection).get_columns("athlete_catalog")}
    if "position" not in catalog_columns:
        connection.execute(text("ALTER TABLE athlete_catalog ADD COLUMN position VARCHAR(8)"))

    qualifier_columns = {
        column["name"]: column for column in inspect(connection).get_columns("target_qualifiers")
    }
    diet_columns = ("slice_key", "comparator", "threshold")
    required = [name for name in diet_columns if not qualifier_columns[name]["nullable"]]
    if required:
        if connection.dialect.name == "sqlite":
            _rebuild_sqlite_target_qualifiers(connection)
        else:
            for name in required:
                connection.execute(
                    text(f"ALTER TABLE target_qualifiers ALTER COLUMN {preparer.quote(name)} DROP NOT NULL")
                )
    existing = {column["name"] for column in inspect(connection).get_columns("target_qualifiers")}
    if "average_stat" not in existing:
        connection.execute(text("ALTER TABLE target_qualifiers ADD COLUMN average_stat VARCHAR(16)"))
    if "position_groups" not in existing:
        connection.execute(text("ALTER TABLE target_qualifiers ADD COLUMN position_groups JSON"))


#: The indexes migration 075 adds for projection retention, by table: the
#: date-ordered walk, then one per foreign key a delete must check.
_PROJECTION_RETENTION_INDEXES: Final[tuple[tuple[str, str], ...]] = (
    ("projection_observations", "ix_projection_observations_observed_at"),
    ("projection_observations", "ix_projection_observations_source_poll"),
    ("latest_player_projections", "ix_latest_player_projections_observation"),
    ("projection_closing_memberships", "ix_projection_closing_memberships_generation"),
    ("projection_provider_polls", "ix_projection_provider_polls_snapshot"),
)


def _add_projection_retention(connection: Connection) -> None:
    """Create the retention run table and the prune indexes (#502).

    Repeatable: ``checkfirst`` skips an existing table.  On SQLite each index
    is created here, only if missing.  On PostgreSQL the indexes are left to
    ``_build_projection_retention_indexes`` after this transaction commits, so
    building them never holds a lock that stops the collector's writes.  A
    fresh database's model-created tables already carry them.
    """

    from app.models.projection_archive import ProjectionRetentionRun

    ProjectionRetentionRun.__table__.create(connection, checkfirst=True)
    if connection.dialect.name == "postgresql":
        return
    for index in _projection_retention_indexes(connection):
        ddl = str(CreateIndex(index).compile(dialect=connection.dialect))
        connection.exec_driver_sql(ddl.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))


def _projection_retention_indexes(connection: Connection) -> list[Any]:
    from app.models import Base

    inspector = inspect(connection)
    return [
        next(index for index in Base.metadata.tables[table_name].indexes if index.name == index_name)
        for table_name, index_name in _PROJECTION_RETENTION_INDEXES
        if inspector.has_table(table_name)
    ]


def _build_projection_retention_indexes(engine: Engine) -> None:
    """Build migration 075's indexes on PostgreSQL without blocking writes.

    Each index is built ``CONCURRENTLY`` on an autocommit connection, outside
    any transaction, under its own session advisory lock so two deploys never
    build at once.  A concurrent build waits for every transaction and snapshot
    older than it, so a migrator waiting for the build must hold neither: it
    polls ``pg_try_advisory_lock`` and sleeps between tries with no
    transaction open, and the lock is not the one the migration transaction
    takes (a migrator blocked inside that transaction would deadlock with the
    build).  A valid index is left alone; an invalid one (an interrupted
    concurrent build leaves one) is dropped concurrently and rebuilt, so a
    rerun converges.
    """

    if engine.dialect.name != "postgresql":
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        lock = {"lock_id": MIGRATION_INDEX_BUILD_LOCK_ID}
        while not connection.execute(text("SELECT pg_try_advisory_lock(:lock_id)"), lock).scalar():
            time.sleep(0.2)
        try:
            preparer = connection.dialect.identifier_preparer
            for index in _projection_retention_indexes(connection):
                valid = connection.execute(
                    text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
                    {"name": index.name},
                ).scalar_one_or_none()
                if valid:
                    continue
                if valid is False:
                    connection.exec_driver_sql(
                        f"DROP INDEX CONCURRENTLY IF EXISTS {preparer.quote(index.name)}"
                    )
                ddl = str(CreateIndex(index).compile(dialect=connection.dialect))
                connection.exec_driver_sql(ddl.replace("CREATE INDEX ", "CREATE INDEX CONCURRENTLY ", 1))
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:lock_id)"), lock)


def downgrade_projection_retention(connection: Connection) -> None:
    """Reverse ``075_projection_retention``; also forgets its migration record.

    Migrations here are forward-only at runtime.  This exists so the change is
    provably reversible: it drops the table and five indexes the migration
    made.  Rows retention already deleted are not restored.
    """

    from app.models.projection_archive import ProjectionRetentionRun

    ProjectionRetentionRun.__table__.drop(connection, checkfirst=True)
    preparer = connection.dialect.identifier_preparer
    for _table_name, index_name in _PROJECTION_RETENTION_INDEXES:
        connection.exec_driver_sql(f"DROP INDEX IF EXISTS {preparer.quote(index_name)}")
    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 75))


def _add_ledger_rebound_type_columns(connection: Connection) -> None:
    """Add the six nullable miss-type rebound counts to the ledger facts (#234).

    NULL means "not derived yet": every fact already stored keeps NULL until
    the idempotent ``scripts/ledger_rebound_types_backfill.py`` re-derives it
    from the archived raw rows, so this migration never invents a count.
    Rerun-safe: a column that already exists (a database created from the
    current model) is left alone.
    """

    from app.domain.rebound_types import REBOUND_TYPE_ATTRIBUTES

    inspector = inspect(connection)
    preparer = connection.dialect.identifier_preparer
    for table in (
        "canonical_game_ledger_team_facts",
        "canonical_game_ledger_player_facts",
    ):
        if not inspector.has_table(table):
            continue
        existing = {column["name"] for column in inspector.get_columns(table)}
        for name in REBOUND_TYPE_ATTRIBUTES:
            if name not in existing:
                connection.execute(
                    text(f"ALTER TABLE {preparer.quote(table)} ADD COLUMN " f"{preparer.quote(name)} INTEGER")
                )


def _add_ledger_player_usage_pct(connection: Connection) -> None:
    """Add the nullable ``usage_pct`` column to the ledger player facts (#236).

    NULL means "not derived yet": the migration invents no value, and
    ``scripts/ledger_usage_backfill.py`` fills it from the archived raw rows.
    Rerun-safe: a database created from the current model already has it.
    """

    inspector = inspect(connection)
    table = "canonical_game_ledger_player_facts"
    if not inspector.has_table(table):
        return
    if "usage_pct" in {column["name"] for column in inspector.get_columns(table)}:
        return
    preparer = connection.dialect.identifier_preparer
    connection.execute(text(f"ALTER TABLE {preparer.quote(table)} ADD COLUMN usage_pct FLOAT"))


def _add_ledger_offensive_possessions(connection: Connection) -> None:
    """Add nullable ``offensive_possessions`` to the ledger player and team facts (#433).

    NULL means "not derived yet": the migration invents no value, and
    ``scripts/ledger_possessions_backfill.py`` fills both from the archived raw
    rows.  Rerun-safe: a database created from the current model already has
    them.
    """

    inspector = inspect(connection)
    preparer = connection.dialect.identifier_preparer
    for table in ("canonical_game_ledger_player_facts", "canonical_game_ledger_team_facts"):
        if not inspector.has_table(table):
            continue
        if "offensive_possessions" in {column["name"] for column in inspector.get_columns(table)}:
            continue
        connection.execute(
            text(f"ALTER TABLE {preparer.quote(table)} ADD COLUMN offensive_possessions FLOAT")
        )


def _add_lineup_segment_makes(connection: Connection) -> None:
    """Add nullable ``fgm`` and ``ftm`` to ``lineup_segment_players`` (crf04/statsplus#500).

    NULL means "collected before the makes were counted": the migration
    invents no value, a split holding such a row serves no makes, and
    ``scripts/lineup_segment_backfill.py --makes`` fills each stored game.  A
    nullable column with no default is a catalog-only change in PostgreSQL,
    so the table is not rewritten.  Rerun-safe: a database created from the
    current model already has them.
    """

    inspector = inspect(connection)
    if not inspector.has_table("lineup_segment_players"):
        return
    present = {column["name"] for column in inspector.get_columns("lineup_segment_players")}
    for name in ("fgm", "ftm"):
        if name not in present:
            connection.execute(text(f"ALTER TABLE lineup_segment_players ADD COLUMN {name} SMALLINT"))


#: Migration 092's columns on ``player_game_tracking`` and their SQL types.
PLAYER_TRACKING_FIELD_COLUMNS = {
    **{
        name: "INTEGER"
        for name in (
            "touches",
            "passes_made",
            "passes_received",
            "secondary_ast",
            "ft_ast",
            "ast_pts_created",
            "contested_fgm",
            "contested_fga",
            "uncontested_fgm",
            "uncontested_fga",
            "rim_dfgm",
            "rim_dfga",
        )
    },
    "dist_miles": "FLOAT",
    "avg_speed": "FLOAT",
}


def _add_player_tracking_fields(connection: Connection) -> None:
    """Add the tracking feeds' other values to ``player_game_tracking`` (crf04/statsplus#564).

    Nullable with no default: NULL means "not collected", so games stored
    before this migration hold NULL until ``scripts/tracking_refresh.py
    --refill`` re-reads them, and PostgreSQL changes only its catalog.
    Rerun-safe: a database created from the current model already has them.
    """

    inspector = inspect(connection)
    if not inspector.has_table("player_game_tracking"):
        return
    present = {column["name"] for column in inspector.get_columns("player_game_tracking")}
    for name, sql_type in PLAYER_TRACKING_FIELD_COLUMNS.items():
        if name not in present:
            connection.execute(text(f"ALTER TABLE player_game_tracking ADD COLUMN {name} {sql_type}"))


def _create_game_context_tables(connection: Connection) -> None:
    """Create the stored per-game team context tables (crf04/statsplus#466).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  The parent is created before the table that references it.  Nothing
    is backfilled: ``scripts/game_context_refresh.py`` fills a season, and
    until then the Matchup reports its ``game_context`` unavailable.
    """
    from app.models.game_context import GameContext, GameContextTeam

    for model in (GameContext, GameContextTeam):
        model.__table__.create(connection, checkfirst=True)


def _create_game_lines_table(connection: Connection) -> None:
    """Create the stored per-game ESPN line table (crf04/statsplus#493).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  Nothing is backfilled: ``scripts/collect_odds.py`` stores each line
    from the next run, and until then a game's ``game_line`` is unavailable.
    """
    from app.models.game_lines import GameLine

    GameLine.__table__.create(connection, checkfirst=True)


def _create_team_lineup_table(connection: Connection) -> None:
    """Create the stored daily lineups table (crf04/statsplus#492).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  Nothing is backfilled: the odds cron's next run stores today's feed.
    """
    from app.models.team_lineup import TeamLineup

    TeamLineup.__table__.create(connection, checkfirst=True)


def _create_minutes_slate_table(connection: Connection) -> None:
    """Create the pushed Minutes Slate documents table (crf04/statsplus#534).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  Nothing is backfilled: the owner pushes each date's document.
    """
    from app.models.minutes_slate import MinutesSlate

    MinutesSlate.__table__.create(connection, checkfirst=True)


def _create_watchlist_tables(connection: Connection) -> None:
    """Create the per-user watchlist, last-changes-check and changes-window tables (crf04/statsplus#558).

    Repeatable: ``checkfirst`` skips an existing table and never touches its
    rows.  Nothing is backfilled: users add players and make their first check.
    """
    from app.models.watchlist import ChangesCheck, ChangesWindow, WatchedPlayer

    WatchedPlayer.__table__.create(connection, checkfirst=True)
    ChangesCheck.__table__.create(connection, checkfirst=True)
    ChangesWindow.__table__.create(connection, checkfirst=True)


#: The CHECK constraints that enumerate the player Diet bases.
_PLAYER_DIET_BASE_CONSTRAINTS: Final[frozenset[str]] = frozenset(
    {
        "ck_player_diet_base",
        "ck_player_diet_volume_unit",
        "ck_player_diet_observation_base",
    }
)


def _admit_rebound_types_player_diet_base(connection: Connection) -> None:
    """Let the player Diet tables name the ``rebound_types`` base (#234).

    The base, volume-unit and observation-base CHECK constraints enumerate the
    Diet bases, so a database created before this base rejects its rows.
    PostgreSQL swaps the three constraints in place; SQLite cannot alter a
    CHECK, so it rebuilds each table from the current model.  Rerun-safe: a
    SQLite table whose definition already names the base is left alone, and
    the PostgreSQL swap is a drop-if-exists plus add.
    """

    from sqlalchemy import CheckConstraint

    from app.models.player_diet import (
        PlayerDietFactRow,
        PlayerDietSurfaceObservationRow,
    )

    inspector = inspect(connection)
    preparer = connection.dialect.identifier_preparer
    for model in (PlayerDietFactRow, PlayerDietSurfaceObservationRow):
        table = model.__table__
        quoted = preparer.quote(table.name)
        if connection.dialect.name == "sqlite":
            # A crash between the rename and the create leaves only the
            # ``__070`` table, so recovery must not require the current one.
            if (
                inspector.has_table(table.name)
                or _sqlite_table_sql(connection, f"{table.name}__070") is not None
            ):
                _rebuild_sqlite_diet_table(connection, table)
            continue
        if not inspector.has_table(table.name):
            continue
        for constraint in table.constraints:
            if not isinstance(constraint, CheckConstraint) or (
                constraint.name not in _PLAYER_DIET_BASE_CONSTRAINTS
            ):
                continue
            name = preparer.quote(constraint.name)
            connection.execute(text(f"ALTER TABLE {quoted} DROP CONSTRAINT IF EXISTS {name}"))
            # NOT VALID makes the add a metadata-only change, so the table is
            # locked for an instant instead of a scan.  Validating would add
            # nothing: every stored row already satisfies the old, narrower
            # CHECK, and each new CHECK admits everything the old one did, so
            # no existing row can violate it.  New writes are checked at once.
            connection.execute(
                text(f"ALTER TABLE {quoted} ADD CONSTRAINT {name} " f"CHECK ({constraint.sqltext}) NOT VALID")
            )


def _sqlite_table_sql(connection: Connection, name: str) -> str | None:
    return connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = :name"), {"name": name}
    ).scalar()


def _rebuild_sqlite_diet_table(connection: Connection, table) -> None:
    """Rebuild one Diet table from the model so its CHECKs name the new base.

    SQLite cannot alter a CHECK.  The rename, create, copy and drop run in one
    explicit transaction, so an interruption leaves the original table.  A
    ``<table>__070`` left behind by an interruption of an older form of this
    migration (DDL had persisted while the copy rolled back) is reconciled on
    retry: its rows are copied into the current table, ignoring any already
    there, and it is dropped.  Every step is therefore safe to repeat.
    """

    preparer = connection.dialect.identifier_preparer
    quoted = preparer.quote(table.name)
    leftover_name = f"{table.name}__070"
    legacy = preparer.quote(leftover_name)
    current_sql = _sqlite_table_sql(connection, table.name)
    leftover_sql = _sqlite_table_sql(connection, leftover_name)
    if leftover_sql is None and current_sql and "rebound_types" in current_sql:
        return
    driver = connection.connection.driver_connection
    if not getattr(driver, "in_transaction", True):
        connection.exec_driver_sql("BEGIN")
    if leftover_sql is None:
        connection.execute(text(f"ALTER TABLE {quoted} RENAME TO {legacy}"))
        current_sql = None
    if current_sql is None:
        table.create(connection)
    columns = ", ".join(preparer.quote(column.name) for column in table.columns)
    connection.execute(text(f"INSERT OR IGNORE INTO {quoted} ({columns}) SELECT {columns} FROM {legacy}"))
    connection.execute(text(f"DROP TABLE {legacy}"))


#: The nightly ranking tables retired by #199, in the order they are dropped.
#: ``opp_shooting_zone`` is deliberately absent: its stream is activated, but
#: the table itself is not retired.
_RETIRED_LEGACY_RANKING_TABLES: Final[tuple[str, ...]] = (
    "general_opponent_stats",
    "catch_and_shoot",
    "pullups",
    "less_than_10_ft",
    "team_play_types",
    "processed_team_assists",
)


def _drop_legacy_ranking_tables(connection: Connection) -> None:
    """Drop the six retired nightly ranking tables (#199).

    The Season Rankings cutover (#198/#225) moved every reader onto the durable
    Matchup publications and the refresh path refuses to write these names, so
    the storage has no reader and no writer left.  ``DROP TABLE IF EXISTS`` is
    understood by both SQLite and PostgreSQL and makes the step idempotent: a
    database that never carried the tables, or one already upgraded, is a
    no-op.  Nothing recreates them, so no data is copied forward.
    """

    for table in _RETIRED_LEGACY_RANKING_TABLES:
        connection.execute(text(f"DROP TABLE IF EXISTS {table}"))


def _create_publication_rebuilds_table(connection: Connection) -> None:
    """Create durable publication-format rebuild operations (#50).

    The table carries a partial unique index restricting one family to a
    single in-flight rebuild.  Both SQLite and PostgreSQL support the partial
    index, so no dialect branch is needed.
    """
    from app.models.collection_control import PublicationRebuild

    PublicationRebuild.__table__.create(connection, checkfirst=True)


def _create_targets_tables(connection: Connection) -> None:
    """Create account-private Targets and their Qualifiers (#244).

    Two tables so a Target's Qualifiers stay first-class rows rather than an
    opaque blob.  Both carry their own indexes: the newest-first listing index
    and the per-account unique index on ``(opponent, qualifier_signature)`` on
    the parent, and the ordered per-target read index on the child.  ``targets``
    is created first because the child's foreign key references it.
    """
    from app.models.target import Target, TargetQualifier

    Target.__table__.create(connection, checkfirst=True)
    TargetQualifier.__table__.create(connection, checkfirst=True)


def _create_publication_repair_groups(connection: Connection) -> None:
    """Persist immutable atomic publication repair group declarations."""

    from app.models.collection_control import (
        PublicationRepairGroup,
        PublicationRepairGroupMember,
    )

    PublicationRepairGroup.__table__.create(connection, checkfirst=True)
    PublicationRepairGroupMember.__table__.create(connection, checkfirst=True)


def _add_repair_group_promotion(connection: Connection) -> None:
    """Record when a repair group's declaration was consumed by a promotion."""

    table = "publication_repair_groups"
    existing = {column["name"] for column in inspect(connection).get_columns(table)}
    if "promoted_at" in existing:
        return
    preparer = connection.dialect.identifier_preparer
    timestamp_type = "TIMESTAMP WITH TIME ZONE" if connection.dialect.name == "postgresql" else "DATETIME"
    connection.execute(
        text(
            f"ALTER TABLE {preparer.quote(table)} ADD COLUMN "
            f"{preparer.quote('promoted_at')} {timestamp_type}"
        )
    )


def _add_target_conditions(connection: Connection) -> None:
    columns = {column["name"] for column in inspect(connection).get_columns("targets")}
    if "conditions" not in columns:
        connection.execute(text("ALTER TABLE targets ADD COLUMN conditions JSON"))


def _add_target_stat_preferences(connection: Connection) -> None:
    columns = {column["name"] for column in inspect(connection).get_columns("targets")}
    if "stat_preferences" not in columns:
        connection.execute(text("ALTER TABLE targets ADD COLUMN stat_preferences JSON"))


def _add_player_diet_shooting_detail(connection: Connection) -> None:
    """Retain the shot-type made/attempted split beside the Diet fact."""

    table = "player_diet_facts"
    if not inspect(connection).has_table(table):
        return
    existing = {column["name"] for column in inspect(connection).get_columns(table)}
    if "shooting_detail" in existing:
        return
    preparer = connection.dialect.identifier_preparer
    connection.execute(
        text(f"ALTER TABLE {preparer.quote(table)} ADD COLUMN " f"{preparer.quote('shooting_detail')} TEXT")
    )


def _create_publication_pointer_history(connection: Connection) -> None:
    """Create the pointer history and seed one row per current active pointer.

    Seeding captures the authority already serving at deploy time (production's
    2025-26 ``player_game_logs``) without inferring it from version statuses.
    Rerun-safe: the table is created ``checkfirst`` and a pointer whose active
    publication already has a history row is not seeded again.
    """

    from app.models.collection_control import PublicationPointerHistory

    PublicationPointerHistory.__table__.create(connection, checkfirst=True)
    inspector = inspect(connection)
    if not inspector.has_table("publication_pointers") or not inspector.has_table("publication_versions"):
        return
    from app.models.collection_control import PublicationPointer, PublicationVersion

    history = PublicationPointerHistory.__table__
    pointer_table = PublicationPointer.__table__
    pointers = connection.execute(
        select(
            pointer_table.c.stream_key,
            pointer_table.c.active_publication_id,
            pointer_table.c.fence,
            pointer_table.c.updated_at,
            PublicationVersion.__table__.c.season,
        )
        .join(
            PublicationVersion.__table__,
            PublicationVersion.__table__.c.publication_id == pointer_table.c.active_publication_id,
        )
        .where(pointer_table.c.active_publication_id.is_not(None))
        .order_by(pointer_table.c.stream_key)
    ).all()
    for stream_key, publication_id, fence, updated_at, season in pointers:
        recorded = connection.execute(
            select(history.c.history_id)
            .where(
                history.c.stream_key == stream_key,
                history.c.publication_id == publication_id,
            )
            .limit(1)
        ).first()
        if recorded is not None:
            continue
        connection.execute(
            history.insert().values(
                history_id=str(uuid.uuid4()),
                stream_key=stream_key,
                publication_id=publication_id,
                season=season,
                fence=int(fence or 0),
                activated_at=updated_at,
            )
        )


def _lineage_is_current(connection: Connection, publication_id: str) -> bool:
    """Whether every game a publication cites still has its current source.

    The same test a correction applies: the publication's recorded source
    observation for each game must be the canonical ledger's current source for
    that game.  A publication with no surviving lineage (pruned, or never
    recorded), or whose ledger is unavailable, cannot be evaluated and is
    treated as stale.
    """

    inspector = inspect(connection)
    if not (
        inspector.has_table("publication_observations")
        and inspector.has_table("collection_observations")
        and inspector.has_table("canonical_game_ledger_games")
    ):
        return False
    rows = connection.execute(
        text(
            "SELECT po.observation_id, co.scope FROM publication_observations po "
            "JOIN collection_observations co ON co.observation_id = po.observation_id "
            "WHERE po.publication_id = :publication_id"
        ),
        {"publication_id": publication_id},
    ).all()
    cited: dict[str, str] = {}
    for observation_id, raw_scope in rows:
        try:
            scope = json.loads(raw_scope)
        except (TypeError, ValueError):
            continue
        game_id = str(scope.get("game_id") or "") if isinstance(scope, dict) else ""
        if game_id:
            cited[game_id] = str(observation_id)
    if not cited:
        return False
    for game_id, observation_id in cited.items():
        current = connection.execute(
            text("SELECT source_observation_id FROM canonical_game_ledger_games " "WHERE game_id = :game_id"),
            {"game_id": game_id},
        ).scalar()
        if current != observation_id:
            return False
    return True


def _reclassify_publication_pointer_history(connection: Connection) -> None:
    """Add ``retired_at``/``retired_by`` and reclassify rollback history once.

    #324 revoked the version every rollback moved away from and kept the
    rollback's source live.  Under the bounded-retention rules a rollback to
    another season is a move, not a rejection, and a restore retires its source.
    #324 wrote nothing durable that tells a rollback's revocation from a
    correction's when both share a fence and an instant (a correction activating
    a publication stamps the same ``now``), so this migration only acts on proof:
    the restore's publication is still the ``rollback`` version a rollback
    created (an ordinary activation never has that status), an earlier row of the
    same season holds a version with the same checksum and cutoff (the source it
    cloned), and the restore's predecessor was revoked at exactly the restore's
    fence and instant.  A restore a later activation already turned ``superseded``
    cannot be proven and is left alone: its withdrawal stays revoked and its
    source unretired, the safe direction, since a correction's revocation is
    never cleared.  A cross-season withdrawal is un-revoked only when its lineage
    is provably current; a withdrawn version whose payload #324 already pruned
    (missing lineage) stays revoked.  Rows written
    from #325 on need no inference: the restore stamps its source's
    ``retired_by``.  State based and rerun-safe.
    """

    from app.models.collection_control import PublicationPointerHistory

    inspector = inspect(connection)
    if not inspector.has_table("publication_pointer_history"):
        return
    existing = {column["name"] for column in inspector.get_columns("publication_pointer_history")}
    timestamp = "TIMESTAMP WITH TIME ZONE" if connection.dialect.name == "postgresql" else "DATETIME"
    for name, type_sql in (("retired_at", timestamp), ("retired_by", "VARCHAR(36)")):
        if name not in existing:
            connection.execute(text(f"ALTER TABLE publication_pointer_history ADD COLUMN {name} {type_sql}"))
    if not inspector.has_table("publication_versions"):
        return
    from app.models.collection_control import PublicationVersion

    history = PublicationPointerHistory.__table__
    versions = PublicationVersion.__table__
    lineage = {
        publication_id: (checksum, cutoff)
        for publication_id, checksum, cutoff in connection.execute(
            select(versions.c.publication_id, versions.c.checksum, versions.c.cutoff)
        )
    }
    rollback_versions = set(
        connection.execute(select(versions.c.publication_id).where(versions.c.status == "rollback")).scalars()
    )
    rows = connection.execute(
        select(
            history.c.history_id,
            history.c.stream_key,
            history.c.publication_id,
            history.c.season,
            history.c.fence,
            history.c.activated_at,
            history.c.revoked_at,
            history.c.revoked_fence,
            history.c.retired_at,
        ).order_by(history.c.stream_key, history.c.fence)
    ).all()
    by_stream: dict[str, list] = {}
    for row in rows:
        by_stream.setdefault(row.stream_key, []).append(row)
    for stream_rows in by_stream.values():
        for index, restore in enumerate(stream_rows):
            if index == 0:
                continue
            withdrawn = stream_rows[index - 1]
            if not (
                withdrawn.revoked_at is not None
                and withdrawn.revoked_fence == restore.fence
                and withdrawn.revoked_at == restore.activated_at
            ):
                continue
            restored = lineage.get(restore.publication_id)
            if restored is None or restore.publication_id not in rollback_versions:
                continue
            source = next(
                (
                    candidate
                    for candidate in reversed(stream_rows[: index - 1])
                    if candidate.season == restore.season
                    and lineage.get(candidate.publication_id) == restored
                ),
                None,
            )
            if source is None:
                continue
            # A proven rollback.  A cross-season one only moved the pointer, but
            # a correction that came later could not stamp the already revoked
            # row, so the withdrawal is cleared only if its lineage is provably
            # still current (the correction's own staleness test).
            if withdrawn.season != restore.season and _lineage_is_current(
                connection, withdrawn.publication_id
            ):
                connection.execute(
                    history.update()
                    .where(history.c.history_id == withdrawn.history_id)
                    .values(revoked_at=None, revoked_fence=None)
                )
            if source.retired_at is None:
                connection.execute(
                    history.update()
                    .where(
                        history.c.history_id == source.history_id,
                        history.c.retired_at.is_(None),
                    )
                    .values(
                        retired_at=restore.activated_at,
                        retired_by=restore.publication_id,
                    )
                )


def _drop_publication_activation_foreign_key(connection: Connection) -> None:
    """Let activation evidence outlive the publication payload it names.

    Pruning deletes payloads that can no longer serve; the RESTRICT foreign key
    would pin every version an explicit activation or family promotion named.
    Rerun-safe: acts only while the foreign key exists.  The table has no
    inbound references, so SQLite rebuilds it, as migration 030 did to add it.
    """

    inspector = inspect(connection)
    table_name = "publication_activations"
    if not inspector.has_table(table_name):
        return
    keys = [
        key
        for key in inspector.get_foreign_keys(table_name)
        if key.get("referred_table") == "publication_versions"
    ]
    if not keys:
        return
    preparer = connection.dialect.identifier_preparer
    old = preparer.quote(table_name)
    if connection.dialect.name == "sqlite":
        rebuilt_name = f"{table_name}__059"
        rebuilt = preparer.quote(rebuilt_name)
        connection.execute(text(f"DROP TABLE IF EXISTS {rebuilt}"))
        connection.execute(
            text(
                f"CREATE TABLE {rebuilt} ("
                "activation_id VARCHAR(36) NOT NULL PRIMARY KEY, "
                "stream_key VARCHAR(96) NOT NULL, "
                "publication_id VARCHAR(36) NOT NULL, "
                "actor VARCHAR(128) NOT NULL, "
                "reason VARCHAR(255) NOT NULL, "
                "fence INTEGER NOT NULL, "
                "created_at DATETIME NOT NULL)"
            )
        )
        connection.execute(
            text(
                f"INSERT INTO {rebuilt} "
                "(activation_id, stream_key, publication_id, actor, reason, fence, created_at) "
                "SELECT activation_id, stream_key, publication_id, actor, reason, fence, "
                f"created_at FROM {old}"
            )
        )
        connection.execute(text(f"DROP TABLE {old}"))
        connection.execute(text(f"ALTER TABLE {rebuilt} RENAME TO {old}"))
        connection.execute(
            text(
                f"CREATE INDEX ix_publication_activations_stream_created "
                f"ON {old} (stream_key, created_at)"
            )
        )
        connection.execute(
            text(
                f"CREATE UNIQUE INDEX uq_publication_activations_stream_publication "
                f"ON {old} (stream_key, publication_id)"
            )
        )
        return
    for key in keys:
        if key.get("name"):
            connection.execute(text(f"ALTER TABLE {old} DROP CONSTRAINT {preparer.quote(key['name'])}"))


def _drop_repair_group_member_publication_foreign_key(connection: Connection) -> None:
    """Let a repair declaration outlive the publication it was declared against.

    A promoted group's displaced publication is deletable by pruning, so the
    RESTRICT foreign key from ``expected_publication_id`` would make pruning
    fail.  Rerun-safe: acts only while the foreign key exists.  The table has no
    inbound references, so SQLite rebuilds it from the current model.
    """

    from app.models.collection_control import PublicationRepairGroupMember

    table = PublicationRepairGroupMember.__table__
    inspector = inspect(connection)
    if not inspector.has_table(table.name):
        return
    keys = [
        key
        for key in inspector.get_foreign_keys(table.name)
        if key.get("referred_table") == "publication_versions"
    ]
    if not keys:
        return
    preparer = connection.dialect.identifier_preparer
    quoted = preparer.quote(table.name)
    if connection.dialect.name == "sqlite":
        legacy = preparer.quote(f"{table.name}__060")
        connection.execute(text(f"DROP TABLE IF EXISTS {legacy}"))
        connection.execute(text(f"ALTER TABLE {quoted} RENAME TO {legacy}"))
        connection.execute(text("DROP INDEX IF EXISTS ix_repair_group_members_stream"))
        table.create(connection)
        connection.execute(
            text(
                f"INSERT INTO {quoted} (group_id, stream_key, expected_publication_id, "
                "expected_fence, created_at) SELECT group_id, stream_key, "
                f"expected_publication_id, expected_fence, created_at FROM {legacy}"
            )
        )
        connection.execute(text(f"DROP TABLE {legacy}"))
        return
    for key in keys:
        if key.get("name"):
            connection.execute(text(f"ALTER TABLE {quoted} DROP CONSTRAINT {preparer.quote(key['name'])}"))


def _drop_parity_artifact_publication_foreign_key(connection: Connection) -> None:
    """Keep adjudication evidence after its publication payload is pruned.

    Rerun-safe: acts only while the foreign key exists. The table has no
    inbound references, so SQLite rebuilds it from the current model.
    """

    from app.models.canonical_game_ledger import LedgerParityArtifact

    table = LedgerParityArtifact.__table__
    inspector = inspect(connection)
    if not inspector.has_table(table.name):
        return
    keys = [
        key
        for key in inspector.get_foreign_keys(table.name)
        if key.get("referred_table") == "publication_versions"
    ]
    if not keys:
        return
    preparer = connection.dialect.identifier_preparer
    quoted = preparer.quote(table.name)
    if connection.dialect.name == "sqlite":
        legacy = preparer.quote(f"{table.name}__061")
        connection.execute(text(f"DROP TABLE IF EXISTS {legacy}"))
        connection.execute(text(f"ALTER TABLE {quoted} RENAME TO {legacy}"))
        connection.execute(text("DROP INDEX IF EXISTS ix_ledger_parity_activation"))
        table.create(connection)
        columns = ", ".join(preparer.quote(column.name) for column in table.columns)
        connection.execute(text(f"INSERT INTO {quoted} ({columns}) SELECT {columns} FROM {legacy}"))
        connection.execute(text(f"DROP TABLE {legacy}"))
        return
    for key in keys:
        if key.get("name"):
            connection.execute(text(f"ALTER TABLE {quoted} DROP CONSTRAINT {preparer.quote(key['name'])}"))


def _add_publication_player_game_log_game_index(connection: Connection) -> None:
    """Index the projection's ``(publication_id, game_id)`` filter.

    The team-rows semi-join and the focal single-game read (#246) both filter
    the projection by exactly these two columns and previously got no index
    for it, unlike the existing player- and opponent-led indexes.
    """

    from app.models.player_game_log import PublicationPlayerGameLog

    if not inspect(connection).has_table(PublicationPlayerGameLog.__tablename__):
        return
    index = next(
        index
        for index in PublicationPlayerGameLog.__table__.indexes
        if index.name == "ix_publication_player_game_logs_game"
    )
    ddl = str(CreateIndex(index).compile(dialect=connection.dialect))
    connection.exec_driver_sql(ddl.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1))


def _add_projection_line_values(connection: Connection) -> None:
    """Add the nullable posted-line column to projection observations and Latest.

    Additive and never backfilled: rows written before this migration keep a
    null line, and the next changed provider snapshot writes its lines.  A
    fresh database already has both columns from the model-created tables, so
    each column is added only when missing and a rerun is a no-op.  Reverse
    by dropping ``line_value`` from both tables; older code never reads it.
    """

    from app.models.projection_archive import (
        LatestPlayerProjection,
        ProjectionObservation,
    )

    preparer = connection.dialect.identifier_preparer
    float_type = Float().compile(dialect=connection.dialect)
    for table in (ProjectionObservation.__table__, LatestPlayerProjection.__table__):
        if not inspect(connection).has_table(table.name):
            continue
        existing = {column["name"] for column in inspect(connection).get_columns(table.name)}
        if "line_value" in existing:
            continue
        connection.execute(
            text(
                f"ALTER TABLE {preparer.quote(table.name)} ADD COLUMN "
                f"{preparer.quote('line_value')} {float_type}"
            )
        )


def _add_projection_side_prices(connection: Connection) -> None:
    """Add nullable Over and Under American price columns to observations and Latest.

    Additive and never backfilled: rows written before this migration keep null
    prices, and the next changed provider snapshot writes them.  A fresh
    database already has the columns from the model-created tables, so each
    column is added only when missing and a rerun is a no-op.  Reverse by
    dropping ``over_price`` and ``under_price`` from both tables; older code
    never reads them.
    """

    from app.models.projection_archive import (
        LatestPlayerProjection,
        ProjectionObservation,
    )

    preparer = connection.dialect.identifier_preparer
    integer_type = Integer().compile(dialect=connection.dialect)
    for table in (ProjectionObservation.__table__, LatestPlayerProjection.__table__):
        if not inspect(connection).has_table(table.name):
            continue
        existing = {column["name"] for column in inspect(connection).get_columns(table.name)}
        for column in ("over_price", "under_price"):
            if column in existing:
                continue
            connection.execute(
                text(
                    f"ALTER TABLE {preparer.quote(table.name)} ADD COLUMN "
                    f"{preparer.quote(column)} {integer_type}"
                )
            )


MIGRATIONS: Final[tuple[Migration, ...]] = (
    Migration(1, "001_create_users", _create_users_table),
    Migration(2, "002_create_data_refresh_jobs", _create_data_refresh_jobs_table),
    Migration(3, "003_durable_data_refresh_queue", _upgrade_data_refresh_jobs_queue),
    Migration(4, "004_create_athlete_catalog", _create_athlete_catalog_tables),
    Migration(5, "005_create_event_catalog", _create_event_catalog_tables),
    Migration(6, "006_create_athlete_mappings", _create_athlete_mapping_tables),
    Migration(
        7,
        "007_create_athlete_mapping_contradictions",
        _create_athlete_mapping_contradictions_table,
    ),
    Migration(8, "008_create_event_mappings", _create_event_mapping_tables),
    Migration(9, "009_create_stats_freshness", _create_stats_freshness_table),
    Migration(10, "010_create_player_pool_snapshots", _create_player_pool_snapshot_table),
    Migration(11, "011_create_player_game_logs", _create_player_game_log_tables),
    Migration(12, "012_create_team_matchup_facts", _create_team_matchup_fact_tables),
    Migration(13, "013_create_player_diet_facts", _create_player_diet_fact_tables),
    Migration(14, "014_create_injury_snapshots", _create_injury_snapshot_table),
    Migration(15, "015_share_injury_source_snapshots", _share_injury_source_snapshots),
    Migration(
        16,
        "016_pbp_game_log_primitives",
        _upgrade_player_game_log_primitives,
    ),
    Migration(17, "017_collection_control_plane", _create_collection_control_plane_tables),
    Migration(18, "018_collection_operations", _upgrade_collection_operations),
    Migration(19, "019_surface_registry_metadata", _upgrade_surface_registry),
    Migration(20, "020_operator_control", _upgrade_operator_control),
    Migration(21, "021_collector_surface_authorization", _upgrade_collector_surface_authorization),
    Migration(22, "022_publication_provenance_reconciliation", _upgrade_provenance_and_reconciliation),
    Migration(23, "023_collector_release_status", _upgrade_collector_release_status),
    Migration(24, "024_canonical_game_ledger", _create_canonical_game_ledger_tables),
    Migration(25, "025_ledger_parity_artifacts", _create_ledger_parity_artifacts),
    Migration(
        26, "026_repair_publication_provenance_foreign_keys", _repair_publication_provenance_foreign_keys
    ),
    Migration(27, "027_bind_ledger_parity_to_publications", _bind_ledger_parity_to_publications),
    # #85 was developed in parallel with #86.  Keep its additive lifecycle
    # evidence migration after the ledger migrations so both histories remain
    # replayable on one linear schema.
    Migration(28, "028_collector_status_transitions", _create_collector_status_transitions),
    Migration(29, "029_publication_activations", _create_publication_activations),
    Migration(30, "030_bind_publication_activation_candidates", _upgrade_publication_activation_constraints),
    Migration(31, "031_repair_canonical_game_ledger_tables", _repair_canonical_game_ledger_tables),
    Migration(32, "032_ledger_raw_row_evidence", _create_ledger_raw_row_evidence),
    Migration(33, "033_ledger_observation_evidence", _create_ledger_observation_evidence),
    Migration(34, "034_team_matchup_ledger_lineage", _add_team_matchup_ledger_lineage),
    Migration(35, "035_governed_catalog_freshness", _backfill_governed_catalog_freshness),
    Migration(
        36,
        "036_publication_player_game_log_projection",
        _create_publication_player_game_log_projection,
    ),
    Migration(
        37,
        "037_team_matchup_publication_lineage",
        _add_team_matchup_publication_lineage,
    ),
    Migration(
        38,
        "038_bind_manifests_to_event_catalog_publications",
        _bind_manifests_to_event_catalog_publications,
    ),
    Migration(
        39,
        "039_bind_publication_versions_to_manifest_authority",
        _bind_publication_versions_to_manifest_authority,
    ),
    Migration(40, "040_projection_archive", _create_projection_archive_tables),
    Migration(
        41,
        "041_projection_archive_transitions",
        _upgrade_projection_archive_transitions,
    ),
    Migration(
        42,
        "042_team_matchup_provider_provenance",
        _add_team_matchup_provider_provenance,
    ),
    Migration(
        43,
        "043_projection_collection_control",
        _create_projection_collection_tables,
    ),
    Migration(
        44,
        "044_projection_closing_sets",
        _create_projection_closing_sets,
    ),
    Migration(
        45,
        "045_projection_mapping_replay",
        _upgrade_projection_mapping_replay,
    ),
    Migration(
        46,
        "046_projection_observation_prices",
        _add_projection_observation_prices,
    ),
    Migration(
        47,
        "047_create_saved_filter_sets",
        _create_saved_filter_sets_table,
    ),
    Migration(
        48,
        "048_drop_legacy_ranking_tables",
        _drop_legacy_ranking_tables,
    ),
    Migration(
        49,
        "049_create_publication_rebuilds",
        _create_publication_rebuilds_table,
    ),
    Migration(
        50,
        "050_create_targets",
        _create_targets_tables,
    ),
    Migration(
        51,
        "051_publication_repair_groups",
        _create_publication_repair_groups,
    ),
    Migration(
        52,
        "052_repair_group_promotion",
        _add_repair_group_promotion,
    ),
    Migration(53, "053_target_conditions", _add_target_conditions),
    Migration(54, "054_target_stat_preferences", _add_target_stat_preferences),
    Migration(
        55,
        "055_player_diet_shooting_detail",
        _add_player_diet_shooting_detail,
    ),
    Migration(
        56,
        "056_publication_player_game_log_game_index",
        _add_publication_player_game_log_game_index,
    ),
    Migration(
        57,
        "057_publication_pointer_history",
        _create_publication_pointer_history,
    ),
    Migration(
        58,
        "058_publication_pointer_history_retirement",
        _reclassify_publication_pointer_history,
    ),
    Migration(
        59,
        "059_publication_activation_outlives_payload",
        _drop_publication_activation_foreign_key,
    ),
    Migration(
        60,
        "060_repair_group_member_outlives_payload",
        _drop_repair_group_member_publication_foreign_key,
    ),
    Migration(
        61,
        "061_parity_artifact_outlives_payload",
        _drop_parity_artifact_publication_foreign_key,
    ),
    Migration(62, "062_user_access_status", _add_user_access_status),
    Migration(63, "063_sportsbook_odds", _create_sportsbook_odds_tables),
    Migration(64, "064_projection_line_values", _add_projection_line_values),
    Migration(65, "065_user_attributions", _create_user_attributions_table),
    Migration(66, "066_rotation_tables", _create_rotation_tables),
    Migration(67, "067_closing_lines", _create_closing_line_tables),
    Migration(68, "068_research_activity", _create_research_activity_tables),
    Migration(
        69,
        "069_ledger_rebound_types",
        _add_ledger_rebound_type_columns,
    ),
    Migration(
        70,
        "070_player_diet_rebound_types_base",
        _admit_rebound_types_player_diet_base,
    ),
    Migration(71, "071_ledger_player_usage_pct", _add_ledger_player_usage_pct),
    Migration(72, "072_projection_side_prices", _add_projection_side_prices),
    Migration(73, "073_usage_events", _create_usage_events_table),
    Migration(74, "074_player_season_stats", _create_player_season_stats_table),
    Migration(
        75,
        "075_projection_retention",
        _add_projection_retention,
        after_commit=_build_projection_retention_indexes,
    ),
    Migration(76, "076_create_reports", _create_reports_table),
    Migration(77, "077_user_public_handle", _add_user_public_handle),
    Migration(78, "078_player_game_tracking", _create_player_game_tracking_table),
    Migration(79, "079_position_qualifiers", _add_position_qualifiers),
    Migration(80, "080_research_feed", _add_research_feed),
    Migration(81, "081_report_edits", _add_report_edits),
    Migration(82, "082_report_origin", _add_report_origin),
    Migration(83, "083_usage_report_published", _admit_report_published_usage_event),
    Migration(84, "084_lineup_segments", _create_lineup_segment_tables),
    Migration(85, "085_ledger_offensive_possessions", _add_ledger_offensive_possessions),
    Migration(86, "086_game_contexts", _create_game_context_tables),
    Migration(87, "087_game_lines", _create_game_lines_table),
    Migration(88, "088_team_lineups", _create_team_lineup_table),
    Migration(89, "089_lineup_segment_makes", _add_lineup_segment_makes),
    Migration(90, "090_minutes_slates", _create_minutes_slate_table),
    Migration(91, "091_watchlist", _create_watchlist_tables),
    Migration(92, "092_player_tracking_fields", _add_player_tracking_fields),
)


def _acquire_migration_lock(connection: Connection) -> None:
    """Serialize PostgreSQL migrations for the duration of their transaction."""
    if connection.dialect.name == "postgresql":
        connection.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": MIGRATION_ADVISORY_LOCK_ID},
        )


def _repair_legacy_matchup_provider_migration(connection: Connection) -> None:
    """Move the pre-linearized provider migration history to version 042.

    One short-lived branch recorded the provider-provenance upgrade as
    ``(40, 040_team_matchup_provider_provenance)``.  Version 040 is now owned
    by the projection archive, so leaving that row in place causes a current
    database to skip the archive and fail when migration 041 runs.  Repair
    only that exact historical name; a legitimate projection-archive row at
    version 040 must remain untouched.
    """

    legacy = (
        connection.execute(
            select(
                _schema_migrations.c.version,
                _schema_migrations.c.name,
                _schema_migrations.c.applied_at,
            ).where(_schema_migrations.c.version == 40)
        )
        .mappings()
        .one_or_none()
    )
    if legacy is None or legacy["name"] != "040_team_matchup_provider_provenance":
        return

    canonical_name = "042_team_matchup_provider_provenance"
    existing_042 = connection.execute(
        select(_schema_migrations.c.name).where(_schema_migrations.c.version == 42)
    ).scalar_one_or_none()
    if existing_042 is not None and existing_042 != canonical_name:
        raise ValueError("migration version 042 has an unexpected name")

    connection.execute(_schema_migrations.delete().where(_schema_migrations.c.version == 40))
    if existing_042 is None:
        connection.execute(
            insert(_schema_migrations).values(
                version=42,
                name=canonical_name,
                applied_at=legacy["applied_at"],
            )
        )


def run_migrations(engine: Engine) -> MigrationResult:
    """Apply pending application-schema migrations to ``engine``.

    Migrations are recorded in ``schema_migrations`` and are safe to run
    repeatedly.  An existing database without the bookkeeping table is
    treated as a pre-migration database: the current model schema is created
    if needed and then marked as applied without touching existing rows.
    """
    from app.utils.db import is_demo_database_url

    if is_demo_database_url(str(engine.url)):
        raise ValueError(
            "The tracked nba_play_types.db is a read-only demo database and "
            "cannot be an application migration target."
        )
    _validate_migration_order()

    with engine.begin() as connection:
        _acquire_migration_lock(connection)
        _migration_metadata.create_all(connection)
        _repair_legacy_matchup_provider_migration(connection)
        applied_versions = {row.version for row in connection.execute(select(_schema_migrations.c.version))}
        applied_names: list[str] = []

        for migration in MIGRATIONS:
            if migration.version in applied_versions:
                continue

            migration.upgrade(connection)
            connection.execute(
                insert(_schema_migrations).values(
                    version=migration.version,
                    name=migration.name,
                )
            )
            applied_versions.add(migration.version)
            applied_names.append(migration.name)

        # Issue #116 extends the already-published migration-036 head.  Run
        # this additive, idempotent compatibility upgrade for databases that
        # recorded 036 before the correction metadata existed; fresh databases
        # have already executed it from the 036 upgrade function above.
        if max(applied_versions, default=0) >= 36:
            _upgrade_correction_propagation(connection)

    for migration in MIGRATIONS:
        if migration.after_commit is not None and migration.version in applied_versions:
            migration.after_commit(engine)

    return MigrationResult(
        applied=tuple(applied_names),
        current_version=max(applied_versions, default=0),
    )


def expected_schema_version() -> int:
    """The migration head the current application code expects to be applied."""
    return max((migration.version for migration in MIGRATIONS), default=0)


def current_schema_version(engine: Engine) -> int | None:
    """Return the highest applied migration version recorded in ``engine``.

    Returns ``None`` when the database has never recorded a migration -- the
    ``schema_migrations`` table is absent, or the object is not a real engine
    that can be inspected -- so callers can treat such a database as "not a
    migrated deployment target" rather than as a database behind version zero.
    The offline suite builds applications with mock engines; those record no
    head and must not read as behind.
    """
    if not isinstance(engine, Engine):
        return None
    try:
        if not inspect(engine).has_table(MIGRATION_TABLE_NAME):
            return None
        with engine.connect() as connection:
            return connection.execute(select(func.max(_schema_migrations.c.version))).scalar()
    except SQLAlchemyError:
        logger.warning(
            "Could not read the applied schema version from %s; treating the "
            "database as an unmigrated target and skipping the schema-drift "
            "guard for this boot.",
            MIGRATION_TABLE_NAME,
            exc_info=True,
        )
        return None


def _validate_migration_order() -> None:
    """Reject duplicate or out-of-order migration definitions early."""
    versions = [migration.version for migration in MIGRATIONS]
    if versions != sorted(set(versions)):
        raise ValueError("Migrations must have unique, increasing versions")
