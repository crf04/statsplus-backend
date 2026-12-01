"""Control-plane services for collection, ingestion, and publication.

These services intentionally accept an injected SQLAlchemy engine and clock so
they can be exercised against a temporary database without provider calls or
credentials.  The only mutable operation on an observation is the first
durable insert; publication pointers are changed under a per-stream fence.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import threading
import uuid
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import (
    Any,
    Final,
    NamedTuple,
)

from cryptography.fernet import Fernet
from cryptography.fernet import InvalidToken as FernetInvalidToken
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, sessionmaker

from app.domain.nba_events import (
    is_completed_non_postponed_event,
    is_final_event,
    is_postponed_event,
    l15_game_ids_by_team,
)
from app.domain.nba_teams import (
    NBA_TEAM_ID_TO_TRICODE as _NBA_TEAM_ID_TO_TRICODE,
)
from app.domain.nba_teams import (
    NBA_TEAM_TRICODE_TO_ID as _NBA_TEAM_TRICODE_TO_ID,
)
from app.domain.nba_teams import (
    NBA_TEAM_TRICODES,
    canonical_nba_team_abbreviation,
)
from app.domain.player_diet_taxonomy import PLAYER_DIET_OBSERVATION_STREAM_KEYS
from app.domain.player_position import POSITION_GROUPS, POSITION_OVERRIDES
from app.domain.publication_integrity import (
    canonical_publication_json,
    publication_payload_checksum,
    publication_payload_matches_checksum,
)
from app.domain.slate_time import slate_date_for_instant
from app.domain.team_matchup_taxonomy import (
    DEFENSIVE_RATING_BASE,
    DEFENSIVE_RATING_METRIC,
    NBA_PUBLICATION_TAXONOMY,
    PLAY_TYPE_STATS,
    PLAY_TYPES,
    SHOT_TYPE_DISPLAY_TO_STORED,
    SHOT_ZONE_SLICES,
    nba_publication_taxonomies,
)
from app.models.athlete_catalog import AthleteCatalog, AthleteCatalogFreshness
from app.models.canonical_game_ledger import (
    CanonicalGameLedgerGame,
    CanonicalGameLedgerPlayerFact,
    CanonicalGameLedgerTeamFact,
    LedgerObservationEvidence,
    LedgerParityArtifact,
)
from app.models.catalogs import SHOOTING_TYPES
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
    CollectorStatusTransition,
    CollectorTokenReplay,
    CollectorUsage,
    CompositionJob,
    CredentialDelivery,
    GovernedNotApplicable,
    OperatorJob,
    PublicationActivation,
    PublicationObservation,
    PublicationPointer,
    PublicationPointerHistory,
    PublicationRepairGroup,
    PublicationRepairGroupMember,
    PublicationStream,
    PublicationVersion,
    ReconciliationItem,
    ValidationSummary,
)
from app.models.event_catalog import EventCatalogEntry, EventCatalogRefresh
from app.services.player_game_log_projection import (
    write_player_game_log_projection,
)
from app.services.publication_authority import (
    resolve_publication_authority,
    verify_publication_authority,
)
from app.services.rebound_types_identity import rebound_identity_failures
from app.services.serving_season import NOT_READY_REASON, readiness_rule
from app.services.shot_type_coverage import (
    DeclaredGameBox,
    PlayerTracking,
    Shortfall,
    ShotTypeCoverageBlocked,
    cover_teams,
    declared_in_window,
    verify_player_coverage,
)
from app.services.team_matchup_publications import (
    NBA_PUBLICATION_STREAM_KEYS,
    PublicationGovernanceUnavailable,
    publication_base_for_stream,
    publication_stream,
    resolve_governed_l15_date_from_by_team,
    resolve_governed_season_is_complete,
    resolve_governed_team_game_ids,
)

logger = logging.getLogger(__name__)

UTC = UTC
CURRENT_ENVELOPE_VERSION = 2
MAX_ENVELOPE_BYTES = 10 * 1024 * 1024
MAX_COMPRESSED_BYTES = 2 * 1024 * 1024
MAX_SCOPE_COUNT = 512
MAX_SCOPE_BYTES = 32 * 1024
MIN_REPAIR_GROUP_MEMBERS = 2
MAX_REPAIR_GROUP_MEMBERS = 8
MAX_REPAIR_GROUP_REASON = 255
OBSERVATION_RETENTION_DAYS = 30
#: An Unpublished Season keeps every superseded version this recent, and only
#: the newest of each week before (crf04/statsplus-backend#626).
AS_OF_DAILY_RETENTION_DAYS = 14
ATHLETE_REUSE_DAYS = 7
# A complete roster snapshot may drop at most this share of the governed
# roster (preseason cuts); a larger drop reads as a truncated provider response.
MAX_IMPLICIT_ATHLETE_TOMBSTONE_SHARE = 0.25
MAX_PAYLOAD_VALUES = 100_000
MAX_PAYLOAD_DEPTH = 64
MAX_RECORDS_PER_OBSERVATION = 100_000
COLLECTOR_LEASE_SECONDS = 30
COLLECTOR_LEASE_RETRY_SECONDS = 1
COMPOSITION_BUSY_RETRY_SECONDS = 30
STALE_ALERT_SECONDS = 60 * 60
ATTENTION_ALERT_SECONDS = 6 * 60 * 60
LIFECYCLE_EVALUATED_STATUSES = ("collecting", "attention", "failed", "complete")
MAX_EVENT_CATALOG_GAMES = 3_000
MAX_ATHLETE_CATALOG_IDENTITIES = 100_000
USAGE_WINDOW_SECONDS = 24 * 60 * 60
USAGE_MAX_POLLS = 100
USAGE_MAX_ENVELOPES = 5_000
USAGE_MAX_BYTES = 50 * 1024 * 1024
USAGE_MAX_CONCURRENCY = 1
MAX_DIAGNOSTIC_AGE_SECONDS = 2_147_483_647
FRESHNESS_RULE_SECONDS = {
    "cutoff_current": STALE_ALERT_SECONDS,
    "daily_recheck": 24 * 60 * 60,
    "seven_day": ATHLETE_REUSE_DAYS * 24 * 60 * 60,
    "request_time": 0,
}
#: Strategies whose streams never publish a cutoff version.  ``request_time``
#: reads a provider on demand, ``never_schedule`` is unavailable by contract,
#: and ``atomic_replace`` is the canonical game ledger: per-game evidence that
#: lands in the ledger tables when a game is accepted and is composed *from*,
#: never published itself.  A cycle owes an active publication at its cutoff
#: only for the remaining, publishing streams.
NON_PUBLISHING_STRATEGIES = frozenset({"request_time", "never_schedule", "atomic_replace"})
#: The collector observation behind both Defensive Rating streams.
DEFENSIVE_RATING_OBSERVATION = "defensive_rating"
NBA_TEAM_IDS = frozenset(str(1610612737 + index) for index in range(30))
NBA_TEAM_ID_TO_TRICODE = {str(key): value for key, value in _NBA_TEAM_ID_TO_TRICODE.items()}
NBA_TRICODE_TO_TEAM_ID = dict(_NBA_TEAM_TRICODE_TO_ID)
REGISTERED_BASES = frozenset({"play_types", "shot_zones", "shot_types", "assist_locations"})
STREAM_BASES: dict[str, frozenset[str]] = {
    "synergy_play_types": frozenset({"play_types"}),
    "grouped_shot_types": frozenset({"shot_types"}),
    "exact_shot_zones": frozenset({"shot_zones"}),
    "synergy_opponent": frozenset({"play_types"}),
    "shot_types_opponent": frozenset({"shot_types"}),
    "shot_zones_opponent": frozenset({"shot_zones"}),
    publication_stream("play_types", "season"): frozenset({"play_types"}),
    publication_stream("shot_types", "season"): frozenset({"shot_types"}),
    publication_stream("shot_types", "l15"): frozenset({"shot_types"}),
    publication_stream("shot_zones", "season"): frozenset({"shot_zones"}),
    publication_stream("shot_zones", "l15"): frozenset({"shot_zones"}),
    "assist_locations": frozenset({"assist_locations"}),
    DEFENSIVE_RATING_OBSERVATION: frozenset({DEFENSIVE_RATING_BASE}),
    publication_stream(DEFENSIVE_RATING_BASE, "season"): frozenset({DEFENSIVE_RATING_BASE}),
    publication_stream(DEFENSIVE_RATING_BASE, "l15"): frozenset({DEFENSIVE_RATING_BASE}),
}
STREAM_REQUIRED_SLICES: dict[str, frozenset[str]] = {
    "synergy_play_types": frozenset(PLAY_TYPES),
    "grouped_shot_types": frozenset(SHOT_TYPE_DISPLAY_TO_STORED),
    "exact_shot_zones": frozenset(SHOT_ZONE_SLICES),
    publication_stream("play_types", "season"): frozenset(PLAY_TYPES),
    publication_stream("shot_types", "season"): frozenset(SHOT_TYPE_DISPLAY_TO_STORED),
    publication_stream("shot_types", "l15"): frozenset(SHOT_TYPE_DISPLAY_TO_STORED),
    publication_stream("shot_zones", "season"): frozenset(SHOT_ZONE_SLICES),
    publication_stream("shot_zones", "l15"): frozenset(SHOT_ZONE_SLICES),
    publication_stream(DEFENSIVE_RATING_BASE, "season"): frozenset({DEFENSIVE_RATING_METRIC}),
    publication_stream(DEFENSIVE_RATING_BASE, "l15"): frozenset({DEFENSIVE_RATING_METRIC}),
    "assist_locations": frozenset(
        {
            "Arc3Assists",
            "Corner3Assists",
            "AtRimAssists",
            "ShortMidRangeAssists",
            "LongMidRangeAssists",
        }
    ),
}
OBSERVATION_BASES: dict[str, str] = {
    "synergy": "play_types",
    "synergy_play_types": "play_types",
    "shot_types": "shot_types",
    "grouped_shot_types": "shot_types",
    "shot_zones": "shot_zones",
    "exact_shot_zones": "shot_zones",
    "synergy_opponent": "play_types",
    "shot_types_opponent": "shot_types",
    "shot_zones_opponent": "shot_zones",
    "assist_locations": "assist_locations",
    DEFENSIVE_RATING_OBSERVATION: DEFENSIVE_RATING_BASE,
}


@dataclass(frozen=True, slots=True)
class SurfaceDefinition:
    """Immutable executable contract for one publication surface."""

    stream_key: str
    provider: str
    owner: str
    scope: str
    required: tuple[str, ...]
    schema: tuple[int, ...]
    complete: str
    strategy: str
    freshness: str
    windows: tuple[str, ...]
    enabled: bool = False
    reason: str | None = None

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


_SURFACE_REGISTRY_RAW: tuple[dict[str, Any], ...] = (
    {
        "stream_key": "event_catalog",
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "whole_season",
        "required": ("event_catalog",),
        "schema": (1, 2),
        "complete": "catalog_complete",
        "strategy": "keyed_reconcile",
        "freshness": "cutoff_current",
        "windows": ("regular_season",),
        "enabled": False,
    },
    {
        "stream_key": "athlete_catalog",
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "whole_season",
        "required": ("athlete_catalog",),
        "schema": (1, 2),
        "complete": "identity_complete",
        "strategy": "keyed_reconcile",
        "freshness": "seven_day",
        "windows": ("regular_season",),
        "enabled": False,
    },
    {
        "stream_key": "canonical_game_ledger",
        "provider": "pbp",
        "owner": "railway",
        "scope": "one_completed_game",
        "required": ("game_stats",),
        "schema": (1, 2),
        "complete": "game_complete",
        "strategy": "atomic_replace",
        "freshness": "daily_recheck",
        "windows": ("regular_season",),
        "enabled": False,
    },
    {
        "stream_key": "player_game_logs",
        "provider": "ledger",
        "owner": "railway",
        "scope": "season_date_query",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("season", "since_date"),
        "enabled": False,
    },
    # ``traditional_opponent`` and ``assist_locations`` are the legacy
    # aggregate keys from before the per-window split.  The Matchup reads and
    # activates ``*_season`` / ``*_l15`` only, and activation already refuses
    # these two.  They stay registered as never-publishing, not retired:
    # ``register_default_streams`` rewrites the persisted strategy on every
    # boot, whereas removing the entry would leave the production rows in
    # place and need a data migration to delete them.
    {
        "stream_key": "traditional_opponent",
        "provider": "ledger",
        "owner": "railway",
        "scope": "season_l15",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "unsupported",
        "strategy": "never_schedule",
        "freshness": "unavailable",
        "windows": ("season", "l15"),
        "enabled": False,
        "reason": "legacy_aggregate_key",
    },
    {
        "stream_key": "assist_locations",
        "provider": "ledger",
        "owner": "railway",
        "scope": "season_l15",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "unsupported",
        "strategy": "never_schedule",
        "freshness": "unavailable",
        "windows": ("season", "l15"),
        "enabled": False,
        "reason": "legacy_aggregate_key",
    },
    {
        "stream_key": "player_per36",
        "provider": "ledger",
        "owner": "railway",
        "scope": "full_regular_season",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("regular_season",),
        "enabled": False,
    },
    {
        "stream_key": "traditional_opponent_season",
        "provider": "ledger",
        "owner": "railway",
        "scope": "season",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    {
        "stream_key": "traditional_opponent_l15",
        "provider": "ledger",
        "owner": "railway",
        "scope": "l15",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("l15",),
        "enabled": False,
    },
    {
        "stream_key": "assist_locations_season",
        "provider": "ledger",
        "owner": "railway",
        "scope": "season",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    {
        "stream_key": "assist_locations_l15",
        "provider": "ledger",
        "owner": "railway",
        "scope": "l15",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("l15",),
        "enabled": False,
    },
    {
        "stream_key": "synergy_play_types",
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "season",
        "required": ("synergy_play_types",),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    # ``grouped_shot_types`` is the observation type the player shot-type
    # normalizer and envelope actually emit.  The registration must name it
    # exactly: ingestion admits only a type the stream requires, and
    # completeness refuses a stream whose required types were not all
    # observed, so a near-miss name rejects the real collector twice.
    {
        "stream_key": "grouped_shot_types",
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "season_l15",
        "required": ("grouped_shot_types",),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("season", "l15"),
        "enabled": False,
    },
    # Named for the observation type the player zone normalizer and envelope
    # actually emit, exactly as ``grouped_shot_types`` above.  The registration
    # previously read ``shot_zones``, a name nothing produces, so ingestion
    # would have refused every real collection and completeness would have
    # refused the stream a second time.  ``register_default_streams`` rewrites
    # ``required_observations`` on every boot, so correcting it here reconciles
    # the already-registered production row without a migration.
    {
        "stream_key": "exact_shot_zones",
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "season_l15",
        "required": ("exact_shot_zones",),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("season", "l15"),
        "enabled": False,
    },
    # The prior registration named a ``player_assists`` observation type
    # nothing produces: no collector normalizer and no backend service ever
    # emits it, so ingestion would refuse every real collection and
    # completeness would refuse the stream a second time (statsplus#280).
    # The stream is instead derived from the canonical game ledger, exactly
    # as ``player_per36`` and ``player_game_logs`` are.
    # ``register_default_streams`` rewrites provider/strategy/required on
    # every boot, so correcting it here reconciles the already-registered
    # production row without a migration.
    {
        "stream_key": "player_assist_locations",
        "provider": "ledger",
        "owner": "railway",
        "scope": "season",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    # Rebound Types (crf04/statsplus#234): the six miss-type rebound slices a
    # team's opponents collect, and the player diet over the same six.  Like the
    # assist-location streams they are derived from the canonical game ledger.
    # They have no legacy source, so activation is not parity-gated; the
    # evidence is the identity against the active traditional OPP_REB.
    {
        "stream_key": "rebound_types_season",
        "provider": "ledger",
        "owner": "railway",
        "scope": "season",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    {
        "stream_key": "rebound_types_l15",
        "provider": "ledger",
        "owner": "railway",
        "scope": "l15",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("l15",),
        "enabled": False,
    },
    {
        "stream_key": "player_rebound_types",
        "provider": "ledger",
        "owner": "railway",
        "scope": "season",
        "required": ("canonical_game_ledger",),
        "schema": (1,),
        "complete": "league_complete",
        "strategy": "ledger_compose",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    # Opponent grouped surfaces are independent publications from their
    # player Diet counterparts.  Keeping a stream per subject/window is what
    # lets a cutover fence only the exact legacy table being refreshed.
    {
        "stream_key": publication_stream("play_types", "season"),
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "season",
        "required": ("synergy_opponent",),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    {
        "stream_key": publication_stream("play_types", "l15"),
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "l15",
        "required": ("synergy_opponent",),
        "schema": (1, 2),
        "complete": "unsupported",
        "strategy": "never_schedule",
        "freshness": "unavailable",
        "windows": ("l15",),
        "enabled": False,
        "reason": "provider_window_unsupported",
    },
    {
        "stream_key": publication_stream("shot_types", "season"),
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "season",
        "required": ("shot_types_opponent",),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    {
        "stream_key": publication_stream("shot_types", "l15"),
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "l15",
        "required": ("shot_types_opponent",),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("l15",),
        "enabled": False,
    },
    {
        "stream_key": publication_stream("shot_zones", "season"),
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "season",
        "required": ("shot_zones_opponent",),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    {
        "stream_key": publication_stream("shot_zones", "l15"),
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "l15",
        "required": ("shot_zones_opponent",),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("l15",),
        "enabled": False,
    },
    # NBA.com's team Defensive Rating (crf04/statsplus#447): one league-wide
    # ``LeagueDashTeamStats`` Advanced read per window, governed like the
    # opponent shot surfaces above.  DRTG reads the Season stream.
    {
        "stream_key": publication_stream(DEFENSIVE_RATING_BASE, "season"),
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "season",
        "required": (DEFENSIVE_RATING_OBSERVATION,),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("season",),
        "enabled": False,
    },
    {
        "stream_key": publication_stream(DEFENSIVE_RATING_BASE, "l15"),
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "l15",
        "required": (DEFENSIVE_RATING_OBSERVATION,),
        "schema": (1, 2),
        "complete": "base_complete",
        "strategy": "snapshot_replace",
        "freshness": "cutoff_current",
        "windows": ("l15",),
        "enabled": False,
    },
    {
        "stream_key": "dfs_boards",
        "provider": "railway",
        "owner": "request_time",
        "scope": "pregame",
        "required": (),
        "schema": (1,),
        "complete": "provider_readable",
        "strategy": "request_time",
        "freshness": "request_time",
        "windows": ("pregame",),
        "enabled": False,
    },
    {
        "stream_key": "injury_reports",
        "provider": "nba",
        "owner": "request_time",
        "scope": "pregame",
        "required": (),
        "schema": (1,),
        "complete": "provider_readable",
        "strategy": "request_time",
        "freshness": "request_time",
        "windows": ("pregame",),
        "enabled": False,
    },
    {
        "stream_key": "synergy:l15",
        "provider": "nba",
        "owner": "residential_collector",
        "scope": "l15",
        "required": ("synergy",),
        "schema": (1, 2),
        "complete": "unsupported",
        "strategy": "never_schedule",
        "freshness": "unavailable",
        "windows": ("l15",),
        "enabled": False,
        "reason": "provider_window_unsupported",
    },
)

SURFACE_REGISTRY: tuple[SurfaceDefinition, ...] = tuple(
    SurfaceDefinition(**definition) for definition in _SURFACE_REGISTRY_RAW
)


def _collector_scope_descriptors(
    scopes: Iterable[str],
    cutoff: datetime,
    *,
    l15_date_from_by_team: Mapping[int, str] | None = None,
) -> list[dict[str, Any]]:
    """Expand frozen surface authority into exact, executable NBA requests."""

    authorized = {str(value) for value in scopes}
    descriptors: list[dict[str, Any]] = []
    synergy = next((value for value in ("synergy_play_types", "synergy") if value in authorized), None)
    shots = next((value for value in ("grouped_shot_types", "shot_types") if value in authorized), None)
    zones = next((value for value in ("exact_shot_zones", "shot_zones") if value in authorized), None)
    opponent_synergy = (
        "synergy_opponent"
        if ("synergy_opponent" in authorized or publication_stream("play_types", "season") in authorized)
        else None
    )
    shot_stream_windows = {
        window for window in ("season", "l15") if publication_stream("shot_types", window) in authorized
    }
    zone_stream_windows = {
        window for window in ("season", "l15") if publication_stream("shot_zones", window) in authorized
    }
    opponent_shots = (
        "shot_types_opponent" if ("shot_types_opponent" in authorized or shot_stream_windows) else None
    )
    opponent_zones = (
        "shot_zones_opponent" if ("shot_zones_opponent" in authorized or zone_stream_windows) else None
    )
    rating_windows = {
        window
        for window in ("season", "l15")
        if publication_stream(DEFENSIVE_RATING_BASE, window) in authorized
    }
    if DEFENSIVE_RATING_OBSERVATION in authorized and not rating_windows:
        rating_windows = {"season", "l15"}
    if opponent_shots and not shot_stream_windows:
        shot_stream_windows = {"season", "l15"}
    if opponent_zones and not zone_stream_windows:
        zone_stream_windows = {"season", "l15"}
    if synergy:
        descriptors.extend(
            {
                "scope": synergy,
                "parameters": {
                    "window": "season",
                    "subject": "player",
                    "play_type": category,
                    "subject_code": "P",
                    "type_grouping": "Offensive",
                    "per_mode": "Totals",
                    "value_mode": "totals",
                    "phase": "Regular Season",
                },
            }
            for category in PLAY_TYPES
        )
    date_to = slate_date_for_instant(_aware(cutoff)).strftime("%m/%d/%Y")
    if shots:
        descriptors.extend(
            {
                "scope": shots,
                "parameters": {
                    "window": "season",
                    "subject": "player",
                    "general_range": category,
                    "date_from": None,
                    "date_to": date_to,
                },
            }
            for category in SHOOTING_TYPES
        )
    if zones:
        # The player zone surface takes three provider reads, so binding the
        # manifest's own date bound is what proves they describe one window.
        descriptors.append(
            {
                "scope": zones,
                "parameters": {
                    "window": "season",
                    "subject": "player",
                    "phase": "Regular Season",
                    "date_from": None,
                    "date_to": date_to,
                },
            }
        )
    if opponent_synergy:
        descriptors.extend(
            {
                "scope": opponent_synergy,
                "parameters": {
                    "window": "season",
                    "subject": "opponent",
                    "play_type": category,
                    "subject_code": "T",
                    "type_grouping": "Defensive",
                    "per_mode": "Totals",
                    "value_mode": "totals_with_minutes",
                },
            }
            for category in PLAY_TYPES
        )
    for team_id in sorted(int(value) for value in NBA_TEAM_IDS):
        for window in ("season", "l15"):
            if window == "l15" and (
                l15_date_from_by_team is not None and team_id not in l15_date_from_by_team
            ):
                continue
            governed = {
                "window": window,
                "subject": "opponent",
                "team_id": team_id,
                "date_from": (
                    l15_date_from_by_team.get(team_id)
                    if window == "l15" and l15_date_from_by_team is not None
                    else None
                ),
                "date_to": date_to,
                "per_mode": "Totals",
                "value_mode": "totals_with_minutes",
            }
            if opponent_shots and window in shot_stream_windows:
                descriptors.extend(
                    {
                        "scope": opponent_shots,
                        "parameters": {
                            **governed,
                            "general_range": category,
                            "per_mode": "Totals",
                            "value_mode": "totals_with_minutes",
                        },
                    }
                    for category in SHOOTING_TYPES
                )
            if opponent_zones and window in zone_stream_windows:
                descriptors.append({"scope": opponent_zones, "parameters": dict(governed)})
    for window in ("season", "l15"):
        # One league-wide read per window.  Last 15 opens league-wide, so its
        # read is issued only once the Event Catalog proves every team's window.
        if window not in rating_windows or (
            window == "l15" and l15_date_from_by_team is not None and not l15_date_from_by_team
        ):
            continue
        descriptors.append(
            {
                "scope": DEFENSIVE_RATING_OBSERVATION,
                "parameters": {"window": window, "subject": "team", "date_to": date_to},
            }
        )
    return descriptors


def _manifest_l15_ready(
    engine: Engine,
    manifest: CollectionManifest | None,
) -> bool:
    """Whether this manifest's governed Last-15 window has opened.

    Read-only and derived from the manifest's own immutable Event Catalog, so
    descriptor issuance, cycle completion, validation, and maintenance all
    agree on the same state.  A manifest that cannot prove readiness -- a
    legacy manifest or temporarily unavailable governance -- is treated as
    ready, so only a proven waiting state suppresses the missing-work signal.
    """

    if manifest is None:
        return True
    from app.services.ledger_runtime import ActiveManifestLedgerGovernanceReader

    try:
        governance = ActiveManifestLedgerGovernanceReader(engine).read_for_composition(
            manifest.season,
            _aware(manifest.cutoff),
            manifest.manifest_id,
        )
    except PublicationGovernanceUnavailable:
        return True
    return governance.l15_ready


def _manifest_l15_date_from_by_team(
    engine: Engine,
    manifest: CollectionManifest,
) -> dict[int, str]:
    """Resolve endpoint boundaries from the manifest's immutable catalog."""

    from app.services.ledger_runtime import ActiveManifestLedgerGovernanceReader

    governance = ActiveManifestLedgerGovernanceReader(engine).read_for_composition(
        manifest.season,
        _aware(manifest.cutoff),
        manifest.manifest_id,
    )
    if not governance.l15_ready:
        # Last 15 is league-wide: until every canonical team has a provable
        # exact window, issue no L15 descriptor for any team.  The window opens
        # on the first cycle where the Event Catalog proves all 30 teams ready.
        return {}
    return governance.expected_l15_date_from_by_team


def _surface_definition(surface: str) -> SurfaceDefinition | None:
    normalized = str(surface or "").strip()
    return next(
        (
            definition
            for definition in SURFACE_REGISTRY
            if normalized == definition.stream_key or normalized in definition.required
        ),
        None,
    )


def _stream_definition(stream: PublicationStream) -> SurfaceDefinition:
    definition = _surface_definition(stream.stream_key)
    if definition is not None:
        # The persisted stream is the deploy-time owner/provider authority;
        # the immutable registry contributes the reviewed scope vocabulary.
        return SurfaceDefinition(
            stream_key=definition.stream_key,
            provider=stream.provider,
            owner=stream.owner,
            scope=definition.scope,
            required=tuple(json.loads(stream.required_observations)) or definition.required,
            schema=tuple(json.loads(stream.schema_versions)),
            complete=stream.completeness_rule,
            strategy=stream.publication_strategy,
            freshness=stream.freshness_rule,
            windows=tuple(json.loads(stream.supported_windows)) or definition.windows,
            enabled=stream.enabled,
            reason=definition.reason,
        )
    return SurfaceDefinition(
        stream_key=stream.stream_key,
        provider=stream.provider,
        owner=stream.owner,
        scope=stream.stream_key,
        required=tuple(json.loads(stream.required_observations)),
        schema=tuple(json.loads(stream.schema_versions)),
        complete=stream.completeness_rule,
        strategy=stream.publication_strategy,
        freshness=stream.freshness_rule,
        windows=tuple(json.loads(stream.supported_windows)),
        enabled=stream.enabled,
    )


def _reject_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _validate_activation_candidate_payload(
    stream_key: str, payload: str, *, season: str, expected_game_ids_by_team=None
) -> None:
    """Validate the immutable fact envelope before binding its pointer.

    Composition validates collection completeness, but that is intentionally
    schema-neutral.  Activation is the irreversible public cutover, so the
    governed database-first streams also need their strict read-side decoder
    to accept the exact candidate that is about to become active.
    """

    decoder_streams = {
        "player_game_logs": "player_game_logs",
        "player_per36": "player_per36",
        "traditional_opponent_season": "traditional_opponent_season",
        "traditional_opponent_l15": "traditional_opponent_l15",
        "assist_locations_season": "assist_locations_season",
        "assist_locations_l15": "assist_locations_l15",
        "rebound_types_season": "rebound_types_season",
        "rebound_types_l15": "rebound_types_l15",
        **{
            stream: stream
            for stream in (
                publication_stream(base, window)
                for base in ("play_types", "shot_types", "shot_zones", DEFENSIVE_RATING_BASE)
                for window in ("season", "l15")
            )
        },
    }
    diet_bases = {
        "synergy_play_types": "play_types",
        "grouped_shot_types": "shot_types",
        "exact_shot_zones": "shot_zones",
        "player_assist_locations": "assist_locations",
        "player_rebound_types": "rebound_types",
    }
    if stream_key not in decoder_streams and stream_key not in diet_bases:
        return
    try:
        document = json.loads(payload, object_pairs_hook=_reject_duplicate_json_keys)
        from app.services.database_first_activation import (
            decode_player_diet,
            decode_player_game_logs,
            decode_player_per36,
            decode_player_shot_zones,
            decode_team_window,
        )

        if stream_key == "player_game_logs":
            decode_player_game_logs(document, season=season)
        elif stream_key == "player_per36":
            decode_player_per36(document, season=season)
        elif stream_key in diet_bases:
            decode_player_diet(
                document,
                base=diet_bases[stream_key],
                retrieved_at=utcnow(),
            )
            if stream_key == "exact_shot_zones":
                # This publication serves two readers, so both read-side
                # decoders must accept the exact candidate that is about to
                # become active -- not only the Diet half.
                decode_player_shot_zones(document)
        else:
            rows = decode_team_window(document, stream_key=decoder_streams[stream_key])
            if expected_game_ids_by_team is not None:
                from app.services.team_matchup_publications import (
                    publication_base_for_stream,
                    validate_publication_rows,
                )

                validate_publication_rows(
                    publication_base_for_stream(decoder_streams[stream_key]),
                    rows,
                    expected_game_ids_by_team=expected_game_ids_by_team,
                    window=("l15" if stream_key.endswith("_l15") else "season"),
                )
    except Exception as error:
        raise ControlPlaneError("publication_candidate_invalid") from error


def _requires_team_window_expectation(stream_key: str) -> bool:
    return stream_key in NBA_PUBLICATION_STREAM_KEYS and publication_base_for_stream(stream_key) is not None


class _ProviderWindowUnavailable(ValueError):
    """Expected provider limitation that must not authorize a publication."""


def _log_shot_type_coverage_blocked(
    *,
    stream_key: str,
    season: str,
    cutoff: datetime,
    governed: Mapping[int, frozenset[str]],
    short_teams: AbstractSet[int],
    unexplained: Sequence[Shortfall] = (),
    declared_absent: AbstractSet[str] = frozenset(),
    ledger_missing: AbstractSet[str] = frozenset(),
) -> None:
    """One line from which the next game NBA.com never tracks can be declared.

    Candidates are the governed games whose two teams are both short.
    """

    teams_by_game: dict[str, set[int]] = {}
    for team_id, game_ids in governed.items():
        for game_id in game_ids:
            teams_by_game.setdefault(game_id, set()).add(team_id)
    candidates = sorted(
        game_id for game_id, teams in teams_by_game.items() if len(teams) == 2 and teams <= short_teams
    )
    shown = ",".join(
        f"{shortfall.participant}:{shortfall.expected_gp:g}/{shortfall.observed_gp:g}"
        for shortfall in unexplained[:25]
    )
    if len(unexplained) > 25:
        shown += f",+{len(unexplained) - 25}"
    logger.warning(
        "shot_type_coverage_blocked stream=%s season=%s cutoff=%s short_teams=%s unexplained=%s "
        "declared_absent=%s candidates=%s%s",
        stream_key,
        season,
        _aware(cutoff).isoformat(),
        ",".join(sorted(NBA_TEAM_ID_TO_TRICODE[str(team_id)] for team_id in short_teams)),
        shown,
        ",".join(sorted(declared_absent)),
        ",".join(candidates),
        f" ledger_missing={','.join(sorted(ledger_missing))}" if ledger_missing else "",
    )


def _declared_game_boxes(
    session: Session,
    *,
    stream_key: str,
    season: str,
    cutoff: datetime,
    governed: Mapping[int, frozenset[str]],
) -> tuple[DeclaredGameBox, ...]:
    """Read each declared untracked game in the window from the governed ledger.

    The game must be the declared pair of teams, and both teams need minutes.
    Orientation is not compared: NBA.com's own game log lists DEN-IND on
    2026-11-07 as an away game for both sides.
    """

    declared = declared_in_window(season, governed)
    if not declared:
        return ()
    game_ids = [game.game_id for game in declared]
    ledger_games = {
        row.game_id: row
        for row in session.scalars(
            select(CanonicalGameLedgerGame).where(
                CanonicalGameLedgerGame.game_id.in_(game_ids),
                CanonicalGameLedgerGame.season == season,
            )
        )
    }
    team_minutes: dict[str, dict[int, float]] = {}
    for game_id, team_id, minutes in session.execute(
        select(
            CanonicalGameLedgerTeamFact.game_id,
            CanonicalGameLedgerTeamFact.team_id,
            CanonicalGameLedgerTeamFact.team_minutes,
        ).where(CanonicalGameLedgerTeamFact.game_id.in_(game_ids))
    ):
        team_minutes.setdefault(game_id, {})[int(team_id)] = float(minutes or 0)
    players: dict[str, set[int]] = {}
    for game_id, player_id in session.execute(
        select(CanonicalGameLedgerPlayerFact.game_id, CanonicalGameLedgerPlayerFact.player_id).where(
            CanonicalGameLedgerPlayerFact.game_id.in_(game_ids),
            CanonicalGameLedgerPlayerFact.minutes > 0,
        )
    ):
        players.setdefault(game_id, set()).add(int(player_id))
    missing = {
        game.game_id
        for game in declared
        if game.game_id not in ledger_games
        or {ledger_games[game.game_id].home_team_id, ledger_games[game.game_id].away_team_id} != game.team_ids
        or set(team_minutes.get(game.game_id, {})) != game.team_ids
        or any(not minutes > 0 for minutes in team_minutes[game.game_id].values())
        or not players.get(game.game_id)
    }
    if missing:
        _log_shot_type_coverage_blocked(
            stream_key=stream_key,
            season=season,
            cutoff=cutoff,
            governed=governed,
            short_teams=frozenset(),
            ledger_missing=missing,
        )
        raise ValueError("declared untracked game ledger facts missing")
    return tuple(
        DeclaredGameBox(
            game=game,
            team_minutes=team_minutes[game.game_id],
            players=frozenset(players[game.game_id]),
        )
        for game in declared
    )


def _assert_zone_reconciliation(document: Mapping[str, Any]) -> None:
    """Repeat the opponent-zone reconciliation against the recorded evidence.

    The collector already refused inconsistent evidence, but a collector's
    success is a claim, not proof.  This is the central boundary: it reads the
    immutable observation and re-derives the same integer identities, so an
    obsolete or tampered-with collector cannot publish the broken rate scale.
    """

    reconciliation = document.get("reconciliation")
    if not isinstance(reconciliation, Mapping):
        raise ValueError("publication zone reconciliation missing")
    totals = reconciliation.get("opponent_totals")
    backcourt = reconciliation.get("Backcourt")
    if not isinstance(totals, Mapping) or not isinstance(backcourt, Mapping):
        raise ValueError("publication zone reconciliation missing")
    zone_values: dict[str, dict[str, float]] = {}
    for record in document.get("records") or ():
        if not isinstance(record, Mapping):
            raise ValueError("publication observation row malformed")
        zone_values[str(record.get("slice_key", record.get("category", "")))] = {
            key: record[key] for key in ("FGM", "FGA") if key in record
        }
    if set(zone_values) != set(SHOT_ZONE_SLICES):
        raise ValueError("publication zone reconciliation incomplete")
    for stat_key in ("FGM", "FGA"):
        try:
            observed = sum(float(zone_values[zone][stat_key]) for zone in SHOT_ZONE_SLICES) + float(
                backcourt[stat_key]
            )
            expected = float(totals[stat_key])
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise ValueError("publication zone reconciliation invalid") from error
        if not math.isfinite(observed) or observed != expected:
            raise ValueError("publication zone reconciliation mismatch")
    # The collector requires the Corner 3 split, so central validation must
    # require it too.  Making it conditional here would let an observation
    # that simply omits the sides skip the identity centrally -- exactly the
    # tampering this boundary exists to catch.
    sides = ("Left Corner 3", "Right Corner 3")
    if not all(isinstance(reconciliation.get(side), Mapping) for side in sides):
        raise ValueError("publication zone reconciliation missing")
    for stat_key in ("FGM", "FGA"):
        try:
            split = sum(float(reconciliation[side][stat_key]) for side in sides)
            combined = float(zone_values["Corner 3"][stat_key])
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise ValueError("publication zone reconciliation invalid") from error
        if split != combined:
            raise ValueError("publication zone reconciliation mismatch")


def _compose_nba_observation_payload(
    session: Session,
    *,
    stream: PublicationStream,
    stream_key: str,
    season: str,
    cutoff: datetime,
    manifest_id: str,
    provenance_ids: set[str],
    expected_game_ids_by_team: Mapping[int, frozenset[str]],
    expected_l15_date_from_by_team: Mapping[int, str] | None = None,
    season_complete: bool = False,
) -> dict[str, Any]:
    """Derive one governed NBA payload only from immutable observations."""

    base = publication_base_for_stream(stream_key)
    window = "l15" if stream_key.endswith("_l15") else "season"
    if base == DEFENSIVE_RATING_BASE:
        return _compose_defensive_rating_payload(
            session,
            stream=stream,
            window=window,
            season=season,
            cutoff=cutoff,
            manifest_id=manifest_id,
            provenance_ids=provenance_ids,
            expected_game_ids_by_team=expected_game_ids_by_team,
        )
    required_types = set(json.loads(stream.required_observations))
    expected_metrics = set(NBA_PUBLICATION_TAXONOMY.get(base or "", ()))
    expected_teams = {int(team_id) for team_id in NBA_TEAM_IDS}
    if not base or not expected_metrics or set(expected_game_ids_by_team) != expected_teams:
        raise ValueError("publication governance is incomplete")
    observations = [
        session.get(CollectionObservation, observation_id) for observation_id in sorted(provenance_ids)
    ]
    # A retried collection accepts a fresh observation for an identity it has
    # already covered — acceptance is append-only evidence, not a replacement —
    # so the same (team, slice) can arrive more than once under one manifest.
    # One payload cell has one source: the latest accepted observation per
    # scope identity wins, and the taxonomy check below still refuses a real
    # duplicate inside a single observation.
    latest: dict[tuple, CollectionObservation] = {}
    for observation in observations:
        if observation is None:
            continue
        try:
            scope_value = json.loads(observation.scope)
        except (TypeError, json.JSONDecodeError):
            scope_value = {}
        identity = (
            observation.observation_type,
            str(scope_value.get("team_id", "")),
            str(scope_value.get("category", scope_value.get("play_type", ""))),
            str(scope_value.get("window", "")),
        )
        held = latest.get(identity)
        if held is None or (_aware(observation.accepted_at), observation.observation_id) > (
            _aware(held.accepted_at),
            held.observation_id,
        ):
            latest[identity] = observation
    observations = sorted(latest.values(), key=lambda row: row.observation_id)
    values: dict[int, dict[str, float]] = {team_id: {} for team_id in expected_teams}
    minutes_by_team: dict[int, float] = {}
    tracking_by_category: dict[str, dict[int, int]] = {}
    sources: list[dict[str, str]] = []
    stat_keys = {
        "play_types": PLAY_TYPE_STATS,
        "shot_types": ("FG2M", "FG2A", "FG3M", "FG3A"),
        "shot_zones": ("FGM", "FGA"),
    }[base]
    for observation in observations:
        if (
            observation is None
            or observation.manifest_id != manifest_id
            or observation.season != season
            or _aware(observation.cutoff) != cutoff
            or observation.provider != stream.provider
            or observation.observation_type not in required_types
        ):
            raise ValueError("publication observation authority mismatch")
        try:
            scope = json.loads(observation.scope)
            document = json.loads(observation.payload)
        except (TypeError, json.JSONDecodeError) as error:
            raise ValueError("publication observation malformed") from error
        if (
            not isinstance(scope, Mapping)
            or str(scope.get("window", "")).casefold() != window
            or not isinstance(document, Mapping)
            or not hmac.compare_digest(_checksum(observation.payload), observation.checksum)
        ):
            raise ValueError("publication observation integrity mismatch")
        scoped_team_id = scope.get("team_id")
        if scoped_team_id is not None:
            try:
                scoped_team_id = int(scoped_team_id)
            except (TypeError, ValueError, OverflowError) as error:
                raise ValueError("publication scope team invalid") from error
        # Every governed opponent base publishes a rate derived here from
        # Totals and the window's authoritative minutes.  An observation still
        # labelled with the provider's own rate scale cannot authorize one.
        if scope.get("value_mode") != "totals_with_minutes":
            raise ValueError("publication value mode unverified")
        if base == "play_types":
            # Synergy's Season endpoint has no DateTo/as-of input.  Its totals
            # can therefore authorize only the manifest slate on which the
            # observation was accepted by the governed collection service.
            # A later collection may not retrospectively label those mutable
            # full-season totals with an older immutable cutoff -- unless the
            # bound Event Catalog shows the Regular Season finished by that
            # cutoff, when the totals can no longer change (statsplus#416's
            # 2025-26 backfill).  The games-played check below still binds
            # every team to the governed games.
            if not season_complete and slate_date_for_instant(
                _aware(observation.accepted_at)
            ) != slate_date_for_instant(cutoff):
                raise _ProviderWindowUnavailable("provider_unbounded_as_of")
        else:
            endpoint_window = scope.get("endpoint_window")
            expected_date_from = (
                (expected_l15_date_from_by_team or {}).get(scoped_team_id) if window == "l15" else None
            )
            if (
                not isinstance(endpoint_window, Mapping)
                or int(endpoint_window.get("last_n_games", -1)) != (15 if window == "l15" else 0)
                or (window == "l15" and expected_date_from is None)
                or endpoint_window.get("date_from") != expected_date_from
                or endpoint_window.get("date_to") != slate_date_for_instant(cutoff).strftime("%m/%d/%Y")
                or scope.get("season") != season
                or scope.get("season_type") != "Regular Season"
            ):
                raise ValueError("provider_window_unverified")
        records = document.get("records")
        if not isinstance(records, list):
            raise ValueError("publication observation rows missing")
        if base == "shot_zones":
            _assert_zone_reconciliation(document)
        sources.append(
            {
                "observation_id": observation.observation_id,
                "checksum": observation.checksum,
            }
        )
        for record in records:
            if not isinstance(record, Mapping):
                raise ValueError("publication observation row malformed")
            try:
                team_id = int(record["team_id"])
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                raise ValueError("publication team identity missing") from error
            if team_id not in expected_teams:
                raise ValueError("publication team identity invalid")
            if scoped_team_id is not None and team_id != scoped_team_id:
                raise ValueError("publication scope team mismatch")
            games_played = record.get("games_played")
            if games_played is None:
                raise ValueError("provider_window_unverified")
            if games_played is not None and (
                isinstance(games_played, bool)
                or not isinstance(games_played, (int, float))
                or not float(games_played).is_integer()
                or int(games_played) != len(expected_game_ids_by_team[team_id])
            ):
                raise ValueError("publication games played mismatch")
            if base in {"play_types", "shot_types", "shot_zones"}:
                minutes = record.get("minutes")
                if isinstance(minutes, bool):
                    raise ValueError("publication minutes invalid")
                try:
                    minutes = float(minutes)
                except (TypeError, ValueError, OverflowError) as error:
                    raise ValueError("publication minutes invalid") from error
                if not math.isfinite(minutes) or minutes <= 0:
                    raise ValueError("publication minutes invalid")
                prior_minutes = minutes_by_team.setdefault(team_id, minutes)
                if prior_minutes != minutes:
                    raise ValueError("publication minutes mismatch")
            category = str(record.get("slice_key", record.get("category", ""))).strip()
            if base == "shot_types":
                category = SHOT_TYPE_DISPLAY_TO_STORED.get(category, category)
                # An observation from before tracking's games travelled has
                # only the box score's.
                tracking_games = record.get("tracking_games_played", games_played)
                if (
                    isinstance(tracking_games, bool)
                    or not isinstance(tracking_games, (int, float))
                    or not float(tracking_games).is_integer()
                ):
                    raise ValueError("publication games played mismatch")
                tracking_by_category.setdefault(category, {})[team_id] = int(tracking_games)
            for stat_key in stat_keys:
                if stat_key not in record:
                    continue
                metric_key = f"{category}_{stat_key}"
                if metric_key not in expected_metrics or metric_key in values[team_id]:
                    raise ValueError("publication observation taxonomy mismatch")
                raw = record[stat_key]
                if isinstance(raw, bool):
                    raise ValueError("publication observation value invalid")
                numeric = float(raw)
                if not math.isfinite(numeric) or numeric < 0:
                    raise ValueError("publication observation value invalid")
                values[team_id][metric_key] = numeric
    # Observations accepted before the optional stats existed carry none of
    # them, and a retry can mix them with newer ones; the league publishes the
    # newest taxonomy it can prove for every team.
    published_metrics = next(
        (
            keys
            for keys in nba_publication_taxonomies(base)
            if all(keys <= set(team_values) for team_values in values.values())
        ),
        None,
    )
    if published_metrics is None:
        raise ValueError("publication observation league incomplete")
    game_ids_by_team = expected_game_ids_by_team
    if base == "shot_types":
        short_teams = {
            team_id
            for tracking in tracking_by_category.values()
            for team_id, games in tracking.items()
            if games < len(expected_game_ids_by_team[team_id])
        }
        try:
            covered = cover_teams(
                expected_game_ids_by_team,
                tracking_gp=[tracking_by_category[category] for category in sorted(tracking_by_category)],
                minutes=minutes_by_team,
                declared=_declared_game_boxes(
                    session,
                    stream_key=stream_key,
                    season=season,
                    cutoff=cutoff,
                    governed=expected_game_ids_by_team,
                ),
            )
        except ShotTypeCoverageBlocked as blocked:
            _log_shot_type_coverage_blocked(
                stream_key=stream_key,
                season=season,
                cutoff=cutoff,
                governed=expected_game_ids_by_team,
                short_teams=short_teams,
                unexplained=blocked.unexplained,
                declared_absent=blocked.declared_absent,
            )
            raise _ProviderWindowUnavailable(blocked.reason) from blocked
        game_ids_by_team = {team_id: team.game_ids for team_id, team in covered.items()}
        minutes_by_team = {team_id: team.minutes for team_id, team in covered.items()}
    rows = []
    for team_id in sorted(expected_teams):
        game_ids = sorted(game_ids_by_team[team_id])
        if not game_ids:
            raise ValueError("publication governed game set empty")
        rows.append(
            {
                "team_id": team_id,
                "team_tricode": NBA_TEAM_ID_TO_TRICODE[str(team_id)],
                "game_ids": game_ids,
                "game_count": len(game_ids),
                "per48": {
                    metric: (values[team_id][metric] * 48.0 / minutes_by_team[team_id])
                    for metric in sorted(published_metrics)
                },
            }
        )
    return {"rows": rows, "source_observations": sources}


def _compose_defensive_rating_payload(
    session: Session,
    *,
    stream: PublicationStream,
    window: str,
    season: str,
    cutoff: datetime,
    manifest_id: str,
    provenance_ids: set[str],
    expected_game_ids_by_team: Mapping[int, frozenset[str]],
) -> dict[str, Any]:
    """Derive one window's NBA.com ``DEF_RATING`` publication (crf04/statsplus#447).

    The window is one league-wide observation.  A retried collection appends
    a fresh one, so every accepted observation must carry this manifest's
    authority and the latest wins.  Its read must be the issued window --
    ``LastNGames`` 0 or 15 up to the cutoff's slate date -- and it must rate
    each of the thirty teams once, over exactly the games the Event Catalog
    governs for that team.  Anything less publishes nothing, so the active
    Publication keeps serving.  The row value is the rating as NBA.com
    publishes it.
    """

    required_types = set(json.loads(stream.required_observations))
    expected_teams = {int(team_id) for team_id in NBA_TEAM_IDS}
    if set(expected_game_ids_by_team) != expected_teams:
        raise ValueError("publication governance is incomplete")
    expected_date_to = slate_date_for_instant(cutoff).strftime("%m/%d/%Y")
    latest: tuple[CollectionObservation, Mapping[str, Any]] | None = None
    for observation_id in sorted(provenance_ids):
        observation = session.get(CollectionObservation, observation_id)
        if observation is None:
            continue
        if (
            observation.manifest_id != manifest_id
            or observation.season != season
            or _aware(observation.cutoff) != cutoff
            or observation.provider != stream.provider
            or observation.observation_type not in required_types
        ):
            raise ValueError("publication observation authority mismatch")
        try:
            scope = json.loads(observation.scope)
            document = json.loads(observation.payload)
        except (TypeError, json.JSONDecodeError) as error:
            raise ValueError("publication observation malformed") from error
        if (
            not isinstance(scope, Mapping)
            or str(scope.get("window", "")).casefold() != window
            or not isinstance(document, Mapping)
            or not hmac.compare_digest(_checksum(observation.payload), observation.checksum)
        ):
            raise ValueError("publication observation integrity mismatch")
        endpoint_window = scope.get("endpoint_window")
        if (
            scope.get("value_mode") != "rating"
            or scope.get("season") != season
            or scope.get("season_type") != "Regular Season"
            or not isinstance(endpoint_window, Mapping)
            or endpoint_window.get("last_n_games") != (15 if window == "l15" else 0)
            or endpoint_window.get("date_from") is not None
            or endpoint_window.get("date_to") != expected_date_to
        ):
            raise ValueError("provider_window_unverified")
        if latest is None or (_aware(observation.accepted_at), observation.observation_id) > (
            _aware(latest[0].accepted_at),
            latest[0].observation_id,
        ):
            latest = (observation, document)
    if latest is None:
        raise ValueError("publication observation rows missing")
    observation, document = latest
    records = document.get("records")
    if not isinstance(records, list):
        raise ValueError("publication observation rows missing")
    ratings: dict[int, float] = {}
    for record in records:
        if not isinstance(record, Mapping):
            raise ValueError("publication observation row malformed")
        try:
            team_id = int(record["team_id"])
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise ValueError("publication team identity missing") from error
        if team_id not in expected_teams or team_id in ratings:
            raise ValueError("publication team identity invalid")
        games_played = record.get("games_played")
        if (
            isinstance(games_played, bool)
            or not isinstance(games_played, (int, float))
            or not float(games_played).is_integer()
            or int(games_played) != len(expected_game_ids_by_team[team_id])
        ):
            raise ValueError("publication games played mismatch")
        rating = record.get(DEFENSIVE_RATING_METRIC)
        if isinstance(rating, bool) or not isinstance(rating, (int, float)):
            raise ValueError("publication observation value invalid")
        rating = float(rating)
        if not math.isfinite(rating) or rating <= 0:
            raise ValueError("publication observation value invalid")
        ratings[team_id] = rating
    if set(ratings) != expected_teams:
        raise ValueError("publication observation league incomplete")
    rows = []
    for team_id in sorted(expected_teams):
        game_ids = sorted(expected_game_ids_by_team[team_id])
        if not game_ids:
            raise ValueError("publication governed game set empty")
        rows.append(
            {
                "team_id": team_id,
                "team_tricode": NBA_TEAM_ID_TO_TRICODE[str(team_id)],
                "game_ids": game_ids,
                "game_count": len(game_ids),
                "per48": {DEFENSIVE_RATING_METRIC: ratings[team_id]},
            }
        )
    return {
        "rows": rows,
        "source_observations": [
            {"observation_id": observation.observation_id, "checksum": observation.checksum}
        ],
    }


#: One player shot-type record's rich evidence, and where each value is
#: published.  Every one is required: a slice that cannot answer the Shooting
#: Type profile's two- and three-point columns must not be published at all
#: rather than published as a fact the read path would report as unavailable.
_PLAYER_SHOT_TYPE_SHOOTING_SOURCES: dict[str, str] = {
    "makes": "makes",
    "two_point_makes": "FG2M",
    "two_point_attempts": "FG2A",
    "two_point_share": "FG2A_FREQUENCY",
    "three_point_makes": "FG3M",
    "three_point_attempts": "FG3A",
    "three_point_share": "FG3A_FREQUENCY",
}


def _player_diet_number(record: Mapping[str, Any], key: str, *, minimum: float = 0.0) -> float:
    """Read one provider number, refusing anything that is not one."""

    if key not in record:
        raise ValueError("publication observation value missing")
    raw = record[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("publication observation value invalid")
    numeric = float(raw)
    if not math.isfinite(numeric) or numeric < minimum:
        raise ValueError("publication observation value invalid")
    return numeric


def _is_player_season_scope(scope: Mapping[str, Any]) -> bool:
    """Is this observation the player, season, Regular Season evidence?

    The same collector surfaces produce opponent-subject, Last-15, and other
    phase evidence under the same observation type.  The player Diet has one
    window and one phase, so anything else is a different fact and is not
    silently composed into it.
    """

    phase = str(scope.get("phase", scope.get("season_type", ""))).strip().casefold()
    return (
        str(scope.get("subject", "")).strip().casefold() == "player"
        and str(scope.get("window", "")).strip().casefold() == "season"
        and phase == "regular season"
    )


def _player_shot_type_tracking(
    scope: Mapping[str, Any], document: Mapping[str, Any], *, cutoff: datetime
) -> PlayerTracking:
    """Read the games by which player tracking proves it covers the governed games.

    NBA player tracking can trail the box score by game-days while still
    answering, and its only tell is a smaller games played.  The observation
    proves its window three times over: every team's box-score games equal
    the games the cutoff governs, every player's tracking games in each
    category equal his box-score games over the same date bound, and every
    player with box-score field-goal attempts has as many games in tracking's
    Overall range as in the box score.  A player tracking has not reached has
    no Overall record at all.  A player whose shots are none of the three
    types has an Overall record and no category record, and is legitimately
    absent from the Diet (crf04/statsplus#386).

    ``shot_type_coverage`` reconciles every category's games at once, net of
    the declared untracked games that are absent from tracking.
    """

    endpoint_window = scope.get("endpoint_window")
    team_games = document.get("team_games_played")
    box_attempts = document.get("box_field_goal_attempts")
    box_games = document.get("box_games_played")
    tracking_games = document.get("tracking_games_played")
    if (
        not isinstance(endpoint_window, Mapping)
        or endpoint_window.get("date_to") != slate_date_for_instant(cutoff).strftime("%m/%d/%Y")
        or not isinstance(team_games, Mapping)
        or not isinstance(box_attempts, Mapping)
        or not isinstance(box_games, Mapping)
        or not isinstance(tracking_games, Mapping)
    ):
        raise _ProviderWindowUnavailable("provider_window_unverified")
    records = document.get("records") or ()
    if not all(isinstance(record, Mapping) for record in records):
        raise ValueError("publication observation row malformed")
    try:
        return PlayerTracking(
            team_box_gp={int(team_id): games for team_id, games in team_games.items()},
            box_gp={int(player_id): games for player_id, games in box_games.items()},
            box_fga={int(player_id): attempts for player_id, attempts in box_attempts.items()},
            overall_gp={int(player_id): games for player_id, games in tracking_games.items()},
            category_gp=tuple(
                (int(record["player_id"]), record.get("box_games_played"), record.get("games_played"))
                for record in records
            ),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("publication observation value invalid") from error


def _short_player_team_ids(
    session: Session, *, season: str, observations: Sequence[PlayerTracking]
) -> set[int]:
    """The ledger teams of every shooter whose tracking trails the box score."""

    short = {
        player_id
        for observation in observations
        for player_id, attempts in observation.box_fga.items()
        if attempts > 0
        and (observation.overall_gp.get(player_id) or 0) < (observation.box_gp.get(player_id) or 0)
    }
    if not short:
        return set()
    return {
        int(team_id)
        for (team_id,) in session.execute(
            select(CanonicalGameLedgerPlayerFact.team_id)
            .join(
                CanonicalGameLedgerGame,
                CanonicalGameLedgerGame.game_id == CanonicalGameLedgerPlayerFact.game_id,
            )
            .where(
                CanonicalGameLedgerGame.season == season,
                CanonicalGameLedgerPlayerFact.player_id.in_(sorted(short)),
                CanonicalGameLedgerPlayerFact.minutes > 0,
            )
            .distinct()
        )
    }


def _compose_player_diet_observation_payload(
    session: Session,
    *,
    stream: PublicationStream,
    stream_key: str,
    season: str,
    cutoff: datetime,
    manifest_id: str,
    provenance_ids: set[str],
    expected_game_ids_by_team: Mapping[int, frozenset[str]] | None = None,
) -> dict[str, Any]:
    """Derive the player shot-type Diet payload from immutable observations.

    This is the player-scoped counterpart of the opponent composer above and
    obeys the same rule: the payload is re-derived here from the accepted
    evidence, so a collector's success is never taken as proof.  The Diet has
    no window, so only the player-subject season Regular Season observations
    authorize it; the opponent, Playoffs, and l15 evidence the same surfaces
    collect belongs to other publications and must never compose into this
    one.

    Completeness is over the categories, not over the players.  Every
    shot-type category must be present, because a missing category would
    silently drop a column from the tab.  A player is not required to appear
    in all three: the provider legitimately omits a player with no attempts
    of a shot type, and the Diet and profile already report a slice a player
    does not have as absent rather than as zero.  Each valid
    ``(player, slice)`` is therefore published on its own.
    """

    if stream_key == "synergy_play_types":
        return _compose_player_synergy_observation_payload(
            session,
            stream=stream,
            season=season,
            cutoff=cutoff,
            manifest_id=manifest_id,
            provenance_ids=provenance_ids,
        )
    if stream_key == "exact_shot_zones":
        return _compose_player_shot_zone_observation_payload(
            session,
            stream=stream,
            season=season,
            cutoff=cutoff,
            manifest_id=manifest_id,
            provenance_ids=provenance_ids,
        )

    from app.services.player_diet import shot_type_shooting_violation

    base = "shot_types"
    required_types = set(json.loads(stream.required_observations))
    expected_slices = set(SHOT_TYPE_DISPLAY_TO_STORED.values())
    # A retried collection appends a fresh observation for an identity it has
    # already covered, so the same (type, category) can arrive more than once
    # under one manifest.  The latest accepted observation per identity wins,
    # matching the opponent composer.  The scan is ordered by acceptance so
    # which observation wins never depends on identifier ordering.
    observations = sorted(
        (
            observation
            for observation_id in sorted(provenance_ids)
            if (observation := session.get(CollectionObservation, observation_id)) is not None
        ),
        key=lambda row: (_aware(row.accepted_at), row.observation_id),
    )
    latest: dict[tuple, CollectionObservation] = {}
    for observation in observations:
        scope_value = _safe_json_mapping(observation.scope)
        if not _is_player_season_scope(scope_value):
            continue
        identity = (
            observation.observation_type,
            str(scope_value.get("category", scope_value.get("general_range", ""))),
        )
        held = latest.get(identity)
        if held is None or (_aware(observation.accepted_at), observation.observation_id) > (
            _aware(held.accepted_at),
            held.observation_id,
        ):
            latest[identity] = observation
    if not latest:
        raise ValueError("publication observation season evidence missing")
    observed_categories: set[str] = set()
    facts: dict[tuple[int, str], dict[str, Any]] = {}
    sources: list[dict[str, str]] = []
    tracking: list[PlayerTracking] = []
    if not expected_game_ids_by_team:
        raise ValueError("publication governance is incomplete")
    for observation in sorted(latest.values(), key=lambda row: row.observation_id):
        if (
            observation.manifest_id != manifest_id
            or observation.season != season
            or _aware(observation.cutoff) != cutoff
            or observation.provider != stream.provider
            or observation.observation_type not in required_types
        ):
            raise ValueError("publication observation authority mismatch")
        try:
            document = json.loads(observation.payload)
        except (TypeError, json.JSONDecodeError) as error:
            raise ValueError("publication observation malformed") from error
        if (
            not isinstance(document, Mapping)
            or document.get("base") != base
            or not hmac.compare_digest(_checksum(observation.payload), observation.checksum)
        ):
            raise ValueError("publication observation integrity mismatch")
        records = document.get("records")
        if not isinstance(records, list):
            raise ValueError("publication observation rows missing")
        tracking.append(
            _player_shot_type_tracking(_safe_json_mapping(observation.scope), document, cutoff=cutoff)
        )
        sources.append(
            {
                "observation_id": observation.observation_id,
                "checksum": observation.checksum,
            }
        )
        for record in records:
            if not isinstance(record, Mapping):
                raise ValueError("publication observation row malformed")
            try:
                player_id = int(record["player_id"])
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                raise ValueError("publication player identity missing") from error
            if player_id <= 0:
                raise ValueError("publication player identity invalid")
            category = str(record.get("category", record.get("slice_key", ""))).strip()
            slice_key = SHOT_TYPE_DISPLAY_TO_STORED.get(category)
            if slice_key is None:
                raise ValueError("publication observation taxonomy mismatch")
            observed_categories.add(slice_key)
            if (player_id, slice_key) in facts:
                raise ValueError("publication observation taxonomy mismatch")
            share = _player_diet_number(record, "share")
            if share > 1:
                raise ValueError("publication observation value invalid")
            volume = _player_diet_number(record, "attempts")
            games_played = _player_diet_number(record, "games_played", minimum=1)
            if not games_played.is_integer():
                raise ValueError("publication observation value invalid")
            shooting = {
                name: _player_diet_number(record, column)
                for name, column in _PLAYER_SHOT_TYPE_SHOOTING_SOURCES.items()
            }
            # The one shooting-split rule, shared with the refresh path, plus
            # the one relationship the split alone cannot state: its makes are
            # a part of this slice's own attempts.
            if shot_type_shooting_violation(shooting) is not None or shooting["makes"] > volume:
                raise ValueError("publication observation value invalid")
            facts[(player_id, slice_key)] = {
                "player_id": player_id,
                "slice_key": slice_key,
                "share": share,
                "volume": volume,
                "games_played": int(games_played),
                "volume_unit": "field_goal_attempts",
                "provider": "nba_stats",
                "shooting": shooting,
            }
    try:
        verify_player_coverage(
            expected_game_ids_by_team,
            tracking,
            declared=_declared_game_boxes(
                session,
                stream_key=stream_key,
                season=season,
                cutoff=cutoff,
                governed=expected_game_ids_by_team,
            ),
        )
    except ShotTypeCoverageBlocked as blocked:
        _log_shot_type_coverage_blocked(
            stream_key=stream_key,
            season=season,
            cutoff=cutoff,
            governed=expected_game_ids_by_team,
            short_teams=_short_player_team_ids(session, season=season, observations=tracking),
            unexplained=blocked.unexplained,
            declared_absent=blocked.declared_absent,
        )
        raise _ProviderWindowUnavailable(blocked.reason) from blocked
    except TypeError as error:
        raise ValueError("publication observation value invalid") from error
    if not facts:
        raise ValueError("publication observation rows missing")
    if observed_categories != expected_slices:
        raise ValueError("publication observation categories incomplete")
    return {
        "base": base,
        "rows": [facts[identity] for identity in sorted(facts)],
        "source_observations": sources,
    }


def _require_player_shot_zone_partition(
    facts: Mapping[tuple[int, str], Mapping[str, Any]],
    makes: Mapping[tuple[int, str], float],
    expected_slices: AbstractSet[str],
) -> None:
    """Require each represented player's own complete five-zone partition.

    The league-wide category union cannot see a player published with four
    slices because a different player supplied the fifth, a player whose
    slices disagree about how many games they describe, or a share that is
    not this player's own portion of their own attempts.  Those are exactly
    the shapes a partial or stitched-together collection produces.

    Diet evidence is season ``Totals``, so makes and attempts are whole
    provider counts; a fractional value is a rounded ``PerGame`` reading
    relabelled, which would understate every published volume.

    A player with no attempts in any published zone has no share to state and
    is legitimately absent from the Diet facts entirely.  Such players are
    still retained in the auxiliary profile population, which the league
    ``PTS%`` reference reads, so this check runs only over players the Diet
    actually represents.
    """

    by_player: dict[int, dict[str, Mapping[str, Any]]] = {}
    for player_id, slice_key in facts:
        by_player.setdefault(player_id, {})[slice_key] = facts[(player_id, slice_key)]
    for player_id, slices in by_player.items():
        if set(slices) != set(expected_slices):
            raise ValueError("publication observation categories incomplete")
        if len({fact["games_played"] for fact in slices.values()}) != 1:
            raise ValueError("publication observation value invalid")
        attempted = 0.0
        for slice_key, fact in slices.items():
            volume = float(fact["volume"])
            if not volume.is_integer():
                raise ValueError("publication observation value invalid")
            if not float(makes[(player_id, slice_key)]).is_integer():
                raise ValueError("publication observation value invalid")
            attempted += volume
        if attempted <= 0:
            raise ValueError("publication observation value invalid")
        for fact in slices.values():
            # The attempts are whole counts, so their sum and this quotient
            # are exact; a share that does not reproduce is a different
            # denominator, not a rounding difference.
            if fact["share"] != float(fact["volume"]) / attempted:
                raise ValueError("publication observation value invalid")


def _compose_player_shot_zone_observation_payload(
    session: Session,
    *,
    stream: PublicationStream,
    season: str,
    cutoff: datetime,
    manifest_id: str,
    provenance_ids: set[str],
) -> dict[str, Any]:
    """Derive the player shot-zone publication from its accepted evidence.

    This is the third player-Diet branch, not a reuse of the shot-type one.
    Zones differ in three ways that the shot-type composer would get wrong:

    * The provider reports one wide row per player, so the whole surface is a
      single observation rather than one per category.  Completeness is still
      over the five published zones, which the one payload must all carry.
    * The Diet volumes are season ``Totals`` while the profile evidence is
      ``PerGame``.  Both value modes are asserted explicitly here, because a
      publication that silently mixed them would report per-game counts as
      season volumes.
    * The publication carries an auxiliary ``profile`` section beside the five
      Diet facts.  Zone Shooting is a product surface with a wider vocabulary
      -- separate corner sides, and ``Backcourt`` as an input to its ``Sum``
      and league reference -- and that vocabulary deliberately does not widen
      the shared Diet/opponent taxonomy.  Every source row is retained, even
      one with no attempts and therefore no Diet facts, because the profile's
      league ``PTS%+`` reference is a mean over the whole population.
    """

    from app.domain.player_shot_zone_taxonomy import (
        PLAYER_SHOT_ZONE_PROFILE_CATEGORIES,
        PLAYER_SHOT_ZONE_PROFILE_METRICS,
        player_shot_zone_profile_violation,
    )

    base = "shot_zones"
    required_types = set(json.loads(stream.required_observations))
    expected_slices = set(SHOT_ZONE_SLICES)
    # One wide response per manifest, but a retried collection appends a fresh
    # observation for the same surface.  The latest accepted one wins, ordered
    # by acceptance so the winner never depends on identifier ordering.
    latest: CollectionObservation | None = None
    for observation_id in sorted(provenance_ids):
        observation = session.get(CollectionObservation, observation_id)
        if observation is None:
            continue
        if not _is_player_season_scope(_safe_json_mapping(observation.scope)):
            continue
        if latest is None or (_aware(observation.accepted_at), observation.observation_id) > (
            _aware(latest.accepted_at),
            latest.observation_id,
        ):
            latest = observation
    if latest is None:
        raise ValueError("publication observation season evidence missing")
    if (
        latest.manifest_id != manifest_id
        or latest.season != season
        or _aware(latest.cutoff) != cutoff
        or latest.provider != stream.provider
        or latest.observation_type not in required_types
    ):
        raise ValueError("publication observation authority mismatch")
    try:
        document = json.loads(latest.payload)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("publication observation malformed") from error
    if (
        not isinstance(document, Mapping)
        or document.get("base") != base
        or not hmac.compare_digest(_checksum(latest.payload), latest.checksum)
    ):
        raise ValueError("publication observation integrity mismatch")
    coverage = document.get("coverage")
    if not isinstance(coverage, Mapping) or (
        coverage.get("profile_value_mode") != "PerGame" or coverage.get("diet_value_mode") != "Totals"
    ):
        # An observation that does not state which per-mode each half was read
        # in cannot authorize either consumer.  The old scalar zone evidence
        # states neither, so it fails closed here as well as at the normalizer.
        raise ValueError("publication observation value mode mismatch")

    records = document.get("records")
    if not isinstance(records, list):
        raise ValueError("publication observation rows missing")
    observed_categories: set[str] = set()
    observed_makes: dict[tuple[int, str], float] = {}
    facts: dict[tuple[int, str], dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, Mapping):
            raise ValueError("publication observation row malformed")
        try:
            player_id = int(record["player_id"])
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise ValueError("publication player identity missing") from error
        if player_id <= 0:
            raise ValueError("publication player identity invalid")
        slice_key = str(record.get("slice_key", record.get("category", ""))).strip()
        if slice_key not in expected_slices:
            raise ValueError("publication observation taxonomy mismatch")
        observed_categories.add(slice_key)
        if (player_id, slice_key) in facts:
            raise ValueError("publication observation taxonomy mismatch")
        share = _player_diet_number(record, "share")
        if share > 1:
            raise ValueError("publication observation value invalid")
        volume = _player_diet_number(record, "attempts")
        games_played = _player_diet_number(record, "games_played", minimum=1)
        if not games_played.is_integer():
            raise ValueError("publication observation value invalid")
        # The zone counterpart of the shot-type shooting rule: a slice's makes
        # are a part of its own attempts.
        makes = _player_diet_number(record, "makes")
        if makes > volume:
            raise ValueError("publication observation value invalid")
        observed_makes[(player_id, slice_key)] = makes
        facts[(player_id, slice_key)] = {
            "player_id": player_id,
            "slice_key": slice_key,
            "share": share,
            "volume": volume,
            "games_played": int(games_played),
            "volume_unit": "field_goal_attempts",
            "provider": "nba_stats",
        }
    if not facts:
        raise ValueError("publication observation rows missing")
    if observed_categories != expected_slices:
        raise ValueError("publication observation categories incomplete")
    _require_player_shot_zone_partition(facts, observed_makes, expected_slices)

    profile = document.get("profile")
    if not isinstance(profile, Mapping) or profile.get("value_mode") != "PerGame":
        raise ValueError("publication observation profile missing")
    if set(profile.get("categories") or ()) != set(PLAYER_SHOT_ZONE_PROFILE_CATEGORIES) or set(
        profile.get("metrics") or ()
    ) != set(PLAYER_SHOT_ZONE_PROFILE_METRICS):
        raise ValueError("publication observation profile taxonomy mismatch")
    profile_rows = profile.get("rows")
    if not isinstance(profile_rows, list) or not profile_rows:
        raise ValueError("publication observation profile missing")
    composed_profile: dict[int, dict[str, Any]] = {}
    for row in profile_rows:
        if not isinstance(row, Mapping):
            raise ValueError("publication observation profile row malformed")
        try:
            player_id = int(row["player_id"])
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise ValueError("publication player identity missing") from error
        if player_id <= 0 or player_id in composed_profile:
            raise ValueError("publication player identity invalid")
        identity = {
            "player_id": player_id,
            "player_name": str(row.get("player_name") or "").strip(),
            "team_id": int(row.get("team_id") or 0),
            "team_abbreviation": str(row.get("team_abbreviation") or "").strip(),
            "age": _player_diet_number(row, "age"),
            "nickname": str(row.get("nickname") or "").strip(),
        }
        if not identity["player_name"] or identity["team_id"] <= 0 or not identity["team_abbreviation"]:
            # The profile is located by the matched player name, so an
            # unidentified row cannot be published as one.
            raise ValueError("publication player identity invalid")
        if row.get("value_mode") != "PerGame":
            # The container label is not enough: a row read in ``Totals`` and
            # dropped into a ``PerGame`` profile would publish season counts
            # as per-game rates.  Each retained source row states its own mode.
            raise ValueError("publication observation value mode mismatch")
        categories: dict[str, dict[str, float | None]] = {}
        for category in PLAYER_SHOT_ZONE_PROFILE_CATEGORIES:
            values: dict[str, Any] = {}
            for metric in PLAYER_SHOT_ZONE_PROFILE_METRICS:
                key = f"{category}_{metric}"
                if key not in row:
                    # An absent key reads as ``None`` and would make a
                    # partially reported category indistinguishable from a
                    # genuinely unreported one.  All three must be present;
                    # all three may still legitimately be ``None``.
                    raise ValueError("publication observation profile taxonomy mismatch")
                values[metric] = row[key]
            if player_shot_zone_profile_violation(values) is not None:
                raise ValueError("publication observation value invalid")
            categories[category] = {
                metric: (None if value is None else float(value)) for metric, value in values.items()
            }
        composed_profile[player_id] = {**identity, "categories": categories}
    if {player_id for player_id, _ in facts} - set(composed_profile):
        raise ValueError("publication observation profile missing")
    return {
        "base": base,
        "rows": [facts[identity] for identity in sorted(facts)],
        "profile": {
            "value_mode": "PerGame",
            "categories": list(PLAYER_SHOT_ZONE_PROFILE_CATEGORIES),
            "metrics": list(PLAYER_SHOT_ZONE_PROFILE_METRICS),
            # The evidence's own order, which is the provider's.  Composition
            # is still fully determined by the immutable observation, and the
            # profile's league ``PTS%`` mean is a floating-point sum over this
            # population -- reordering it moves published values in their last
            # digit.  The Diet rows above are sorted, as the sibling streams'
            # are, because nothing derives a total from their order.
            "rows": list(composed_profile.values()),
        },
        "source_observations": [
            {
                "observation_id": latest.observation_id,
                "checksum": latest.checksum,
            }
        ],
    }


def _compose_player_synergy_observation_payload(
    session: Session,
    *,
    stream: PublicationStream,
    season: str,
    cutoff: datetime,
    manifest_id: str,
    provenance_ids: set[str],
) -> dict[str, Any]:
    """Aggregate all eleven player categories from their latest source rows.

    A player withheld only because NBA.com is mid-refresh keeps the rows of
    the newest earlier version that had him, listed under ``carried_players``.
    """
    from app.domain.player_synergy import aggregate_player_synergy

    latest: dict[str, CollectionObservation] = {}
    for observation_id in sorted(provenance_ids):
        observation = session.get(CollectionObservation, observation_id)
        if (
            observation is None
            or observation.manifest_id != manifest_id
            or observation.season != season
            or _aware(observation.cutoff) != cutoff
            or observation.provider != stream.provider
            or observation.observation_type != "synergy_play_types"
        ):
            raise ValueError("publication observation authority mismatch")
        scope = _safe_json_mapping(observation.scope)
        category = str(scope.get("play_type", scope.get("category", "")))
        if (
            scope.get("window") != "season"
            or scope.get("phase") != "Regular Season"
            or scope.get("subject") != "player"
            or scope.get("value_mode") != "totals"
            or scope.get("type_grouping") != "Offensive"
            or category not in PLAY_TYPES
            or ("category" in scope and scope["category"] != category)
        ):
            raise ValueError("publication observation scope mismatch")
        held = latest.get(category)
        if held is None or (_aware(observation.accepted_at), observation.observation_id) > (
            _aware(held.accepted_at),
            held.observation_id,
        ):
            latest[category] = observation
    if set(latest) != set(PLAY_TYPES):
        raise ValueError("publication observation categories incomplete")
    records: list[dict[str, Any]] = []
    sources: list[dict[str, str]] = []
    for category, observation in sorted(latest.items()):
        try:
            document = json.loads(observation.payload)
        except (TypeError, json.JSONDecodeError) as error:
            raise ValueError("publication observation malformed") from error
        if (
            not isinstance(document, Mapping)
            or document.get("base") != "play_types"
            or not hmac.compare_digest(_checksum(observation.payload), observation.checksum)
        ):
            raise ValueError("publication observation integrity mismatch")
        category_records = document.get("records")
        if not isinstance(category_records, list) or not category_records:
            raise ValueError("publication observation rows missing")
        for record in category_records:
            if not isinstance(record, Mapping) or record.get("category") != category:
                raise ValueError("publication observation taxonomy mismatch")
            records.append(record)
        sources.append({"observation_id": observation.observation_id, "checksum": observation.checksum})
    rows, withheld_players = aggregate_player_synergy(records)
    carried_rows, carried_from = _carry_torn_synergy_players(
        session,
        stream_key=stream.stream_key,
        season=season,
        cutoff=cutoff,
        torn={
            player_id
            for player_id, reason in withheld_players.items()
            if reason == "inconsistent team games played"
        },
    )
    rows = sorted(rows + carried_rows, key=lambda row: row["player_id"])
    if not rows:
        raise ValueError("publication observation rows missing")
    return {
        "base": "play_types",
        "rows": rows,
        "source_observations": sources,
        "withheld_players": [
            {"player_id": player_id, "reason": reason}
            for player_id, reason in sorted(withheld_players.items())
            if player_id not in carried_from
        ],
        "carried_players": [
            {"player_id": player_id, **origin} for player_id, origin in sorted(carried_from.items())
        ],
    }


def _carry_torn_synergy_players(
    session: Session,
    *,
    stream_key: str,
    season: str,
    cutoff: datetime,
    torn: set[int],
) -> tuple[list[dict[str, Any]], dict[int, dict[str, str]]]:
    """Each torn player's rows from the newest earlier version that had him.

    NBA.com refreshes Synergy one play type at a time over hours after a game
    night, so mid-refresh a player's categories disagree on games played and
    he is withheld whole (crf04/statsplus#516).  His last coherent rows, one
    game stale, serve until the refresh completes.  Only versions at or before
    this cutoff count, so a composition never reads a later cutoff's games,
    and a withdrawn version is never a source.  A version the reader would
    refuse (checksum, authority, or Diet decoder) is skipped.  Each player
    maps to the version his rows were first published in and its manifest.
    """

    rows: list[dict[str, Any]] = []
    carried_from: dict[int, dict[str, str]] = {}
    if not torn:
        return rows, carried_from
    earlier = session.scalars(
        select(PublicationVersion.publication_id)
        .where(
            PublicationVersion.stream_key == stream_key,
            PublicationVersion.season == season,
            PublicationVersion.cutoff <= cutoff,
            ~publication_withdrawn(PublicationVersion.publication_id),
        )
        .order_by(PublicationVersion.cutoff.desc(), PublicationVersion.version.desc())
    ).all()
    verified_catalogs: set[tuple[str, str]] = set()
    for publication_id in earlier:
        pending = torn - set(carried_from)
        if not pending:
            break
        source = session.get(PublicationVersion, publication_id)
        if not publication_payload_matches_checksum(source.payload, source.checksum):
            continue
        try:
            verify_publication_authority(session, source, verified_payloads=verified_catalogs)
            _validate_activation_candidate_payload(stream_key, source.payload, season=season)
        except (PublicationGovernanceUnavailable, ControlPlaneError):
            continue
        document = json.loads(source.payload)
        origins = {
            int(entry["player_id"]): {
                "publication_id": entry["publication_id"],
                "manifest_id": entry["manifest_id"],
            }
            for entry in document.get("carried_players", ())
        }
        found = {row["player_id"] for row in document["rows"] if row["player_id"] in pending}
        rows.extend(row for row in document["rows"] if row["player_id"] in found)
        carried_from.update(
            {
                player_id: origins.get(
                    player_id, {"publication_id": source.publication_id, "manifest_id": source.manifest_id}
                )
                for player_id in found
            }
        )
    return rows, carried_from


def _surface_names(definition: SurfaceDefinition, observation_type: str | None = None) -> set[str]:
    names = {definition.stream_key, definition.scope, *definition.required}
    if observation_type:
        names.add(str(observation_type).strip())
    return {name for name in names if name}


def _claims_allow_surface(
    claims: CollectorClaims,
    *,
    definition: SurfaceDefinition,
    provider: str | None = None,
    surface: str | None = None,
) -> bool:
    """Require owner/provider/surface authorization for one governed surface."""

    providers = {str(value).strip() for value in claims.providers if str(value).strip()}
    surfaces = {str(value).strip() for value in claims.surfaces if str(value).strip()}
    if not claims.owner or claims.owner != definition.owner:
        return False
    if provider is not None and provider != definition.provider:
        return False
    if definition.provider not in providers:
        return False
    allowed_names = _surface_names(definition, surface)
    return bool(allowed_names.intersection(surfaces))


def _identity_matches_claims(identity: CollectorIdentity, claims: CollectorClaims) -> bool:
    """Reject forged/manual claims that do not match the persisted identity."""

    try:
        providers = frozenset(json.loads(identity.providers or "[]"))
        surfaces = frozenset(json.loads(identity.surfaces or "[]"))
    except (TypeError, json.JSONDecodeError):
        return False
    return (
        identity.identity_id == claims.collector_id
        and identity.revoked_at is None
        and identity.environment == claims.environment
        and identity.owner == claims.owner
        and claims.providers <= providers
        and claims.surfaces <= surfaces
    )


def utcnow() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _ledger_sources_at(session: Session, current: set[tuple[str, str]], at: datetime) -> set[tuple[str, str]]:
    """The ``(game_id, source_observation_id)`` each of ``current`` games had at ``at``.

    The ledger replaces a corrected game's source in place and records each
    source as that game's evidence when it accepts it, so a game whose
    current source was recorded after ``at`` had then the one evidence row
    recorded last at or before ``at``.  Any other game keeps its current pair.
    """

    rows = session.execute(
        select(
            LedgerObservationEvidence.game_id,
            LedgerObservationEvidence.observation_id,
            LedgerObservationEvidence.created_at,
        ).where(LedgerObservationEvidence.game_id.in_(tuple(sorted({game_id for game_id, _ in current}))))
    ).all()
    at = _aware(at)
    recorded: dict[str, dict[str, datetime]] = {}
    for row in rows:
        recorded.setdefault(str(row.game_id), {})[str(row.observation_id)] = _aware(row.created_at)
    pairs = set()
    for game_id, observation_id in current:
        evidence = recorded.get(game_id, {})
        accepted = evidence.get(observation_id)
        earlier = {
            observation: created_at for observation, created_at in evidence.items() if created_at <= at
        }
        latest = max(earlier.values(), default=None)
        held = [observation for observation, created_at in earlier.items() if created_at == latest]
        if accepted is not None and accepted > at and len(held) == 1:
            observation_id = held[0]
        pairs.add((game_id, observation_id))
    return pairs


def composing_ledger_manifest(
    session: Session,
    *,
    season: str,
    cutoff: datetime,
    manifest_id: str | None = None,
) -> CollectionManifest:
    """Return the manifest a ledger composition at ``cutoff`` is bound to.

    The cycle doing the composing owns it: the ledger manifest whose cutoff is
    the composition's, named by its job or else the season's only one at that
    cutoff.  Its Event Catalog governs every game the composition rests on,
    whichever earlier night's manifest accepted the game's evidence.
    """

    if manifest_id is not None:
        manifest = session.get(CollectionManifest, manifest_id)
        manifests = [manifest] if manifest is not None else []
    else:
        manifests = list(
            session.scalars(
                select(CollectionManifest).where(
                    CollectionManifest.season == season,
                    CollectionManifest.cutoff == _aware(cutoff),
                )
            )
        )
    if (
        len(manifests) != 1
        or manifests[0].season != season
        or _aware(manifests[0].cutoff) != _aware(cutoff)
        or "canonical_game_ledger" not in set(json.loads(manifests[0].scopes))
        or 1 not in set(json.loads(manifests[0].accepted_versions))
    ):
        raise ControlPlaneError("ledger_provenance_manifest_mismatch")
    return manifests[0]


def _catalog_game_identities(payload: str, cutoff: datetime) -> dict[str, tuple[date, int, int]]:
    """Each game an Event Catalog governs at ``cutoff``, by game ID.

    A governed game is final, not postponed, and tipped by ``cutoff``.  Its
    identity is its tip's Eastern date, the canonical game date, and its home
    and away teams.  A game stored on its tip's UTC date is misdated, so
    publishing it would bar its withdrawal.
    """

    identities = {}
    for event in _catalog_rows(json.loads(payload), catalog_type="event") or ():
        if not isinstance(event, Mapping) or not is_completed_non_postponed_event(event):
            continue
        try:
            tip = datetime.fromisoformat(
                str(event.get("scheduled_at", event.get("date", event.get("game_date")))).replace(
                    "Z", "+00:00"
                )
            )
            teams = (int(event["home_team_id"]), int(event["away_team_id"]))
        except (KeyError, TypeError, ValueError):
            continue
        if tip.tzinfo is not None and tip <= _aware(cutoff):
            game_id = str(event.get("nba_game_id", event.get("game_id", event.get("id")))).strip()
            identities[game_id] = (slate_date_for_instant(tip), *teams)
    return identities


def _iso(value: datetime | None) -> str | None:
    return _aware(value).isoformat() if value is not None else None


def _bootstrap_dict(row: BootstrapRequest) -> dict[str, Any]:
    """Serialize bootstrap state without returning catalog payload facts."""

    return {
        "request_id": row.request_id,
        "season": row.season,
        "catalog_type": row.catalog_type,
        "cutoff": _iso(row.cutoff),
        "status": row.status,
        "expires_at": _iso(row.expires_at),
        "catalog_version": row.catalog_version,
        "completed_at": _iso(row.completed_at),
        "failure_reason": row.failure_reason,
    }


def _json(value: Any) -> str:
    return canonical_publication_json(value)


def _safe_json_values(value: Any) -> tuple[str, ...]:
    """Decode legacy JSON list/scalar fields without throwing on old rows."""

    if value is None or value == "":
        return ()
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError, json.JSONDecodeError):
        return ()
    if isinstance(parsed, list):
        return tuple(
            str(item)
            for item in parsed
            if isinstance(item, (str, int)) and not isinstance(item, bool) and str(item)
        )
    if isinstance(parsed, (str, int)) and not isinstance(parsed, bool):
        return (str(parsed),)
    return ()


def _safe_json_mapping(value: Any) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _governed_l15_game_ids(
    session: Session,
    *,
    season: str,
    cutoff: datetime,
) -> frozenset[str]:
    """Return the exact Event Catalog game union selected by every team L15."""

    events = (
        session.execute(
            select(EventCatalogEntry.__table__)
            .where(
                EventCatalogEntry.season == season,
                EventCatalogEntry.classification == "Regular Season",
                EventCatalogEntry.scheduled_at <= cutoff,
            )
            .order_by(
                EventCatalogEntry.scheduled_at,
                EventCatalogEntry.nba_game_id,
            )
        )
        .mappings()
        .all()
    )
    selected_by_team = l15_game_ids_by_team(
        event for event in events if is_final_event(event) and not is_postponed_event(event)
    )
    return frozenset(game_id for selected in selected_by_team.values() for game_id in selected)


def _completed_ledger_l15_game_ids(
    session: Session,
    *,
    stream: PublicationStream,
    season: str,
    cutoff: datetime,
) -> frozenset[str] | None:
    """Return a proven completed L15 selection, or ``None`` if it is uncertain."""

    if stream.provider != "ledger" or set(json.loads(stream.supported_windows)) != {"l15"}:
        return None
    governed_game_ids = _governed_l15_game_ids(
        session,
        season=season,
        cutoff=cutoff,
    )
    pointer = session.get(PublicationPointer, stream.stream_key)
    publication = (
        session.get(PublicationVersion, pointer.active_publication_id)
        if pointer is not None and pointer.active_publication_id
        else None
    )
    if publication is None or publication.season != season or _aware(publication.cutoff) != cutoff:
        publication = session.scalar(
            select(PublicationVersion)
            .where(
                PublicationVersion.stream_key == stream.stream_key,
                PublicationVersion.season == season,
                PublicationVersion.cutoff == cutoff,
                PublicationVersion.status.in_(("active", "candidate")),
            )
            .order_by(PublicationVersion.version.desc())
            .limit(1)
        )
    if publication is None:
        return None
    publication_game_ids = frozenset(
        game_id
        for observation in session.scalars(
            select(
                CollectionObservation,
            )
            .join(
                PublicationObservation,
                PublicationObservation.observation_id == CollectionObservation.observation_id,
            )
            .where(
                PublicationObservation.publication_id == publication.publication_id,
            )
        )
        if (game_id := str(_safe_json_mapping(observation.scope).get("game_id") or ""))
    )
    # Publication provenance is the durable proof that this exact governed
    # L15 selection completed.  A mismatch must fail open to reconciliation.
    if governed_game_ids and publication_game_ids == governed_game_ids:
        return governed_game_ids
    return None


def _add_publication_evidence(
    session: Session,
    *,
    stream_key: str,
    publication_id: str,
    provenance_ids: set[str],
    payload: Any,
    now: datetime,
) -> None:
    """Name every observation a new version's rows rest on, so retention keeps it.

    Rows carried from an earlier version (``carried_players``) rest on their
    origin manifest's observations, which can outlive the origin version.
    """

    for observation_id in sorted(provenance_ids):
        session.add(
            PublicationObservation(
                publication_id=publication_id,
                observation_id=observation_id,
                role="completeness_evidence",
                created_at=now,
            )
        )
    carried_manifests = (
        {str(entry["manifest_id"]) for entry in payload.get("carried_players", ())}
        if isinstance(payload, Mapping)
        else set()
    )
    if not carried_manifests:
        return
    stream = session.get(PublicationStream, stream_key)
    for observation in session.scalars(
        select(CollectionObservation)
        .where(
            CollectionObservation.manifest_id.in_(sorted(carried_manifests)),
            CollectionObservation.provider == stream.provider,
            CollectionObservation.observation_type.in_(json.loads(stream.required_observations)),
            CollectionObservation.observation_id.not_in(provenance_ids),
        )
        .order_by(CollectionObservation.observation_id)
    ):
        if _observation_matches_scope(observation, stream):
            session.add(
                PublicationObservation(
                    publication_id=publication_id,
                    observation_id=observation.observation_id,
                    role="carried_evidence",
                    slice_key=observation.manifest_id,
                    created_at=now,
                )
            )


def _write_publication_projection(
    session: Session,
    publication: PublicationVersion,
    payload: Any,
) -> None:
    """Keep immutable query projections atomic with their publication."""

    if publication.stream_key != "player_game_logs":
        return
    try:
        write_player_game_log_projection(
            session,
            publication.publication_id,
            payload,
            season=publication.season,
        )
    except ValueError as error:
        raise ControlPlaneError("publication_payload_invalid") from error


def _add_audit(
    session: Session,
    *,
    actor: str,
    action: str,
    resource: str,
    reason: str,
    details: Mapping[str, Any] | None = None,
    created_at: datetime | None = None,
) -> AuditEvent:
    """Append one bounded, non-secret lifecycle record to the audit log."""

    row = AuditEvent(
        event_id=_uuid(),
        actor=str(actor)[:128],
        action=str(action)[:64],
        resource=str(resource)[:128],
        reason=str(reason)[:255],
        details=_json(dict(details or {}))[:16_384],
        created_at=created_at or utcnow(),
    )
    session.add(row)
    return row


def _checksum(value: bytes | str) -> str:
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def decompress_gzip_limited(
    raw: bytes, *, max_output_bytes: int, max_input_bytes: int = MAX_COMPRESSED_BYTES
) -> bytes:
    """Decompress gzip without allocating beyond either wire ceiling."""

    if not isinstance(raw, (bytes, bytearray)) or len(raw) > max_input_bytes:
        raise ControlPlaneError("payload_too_large")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    output = bytearray()
    try:
        for offset in range(0, len(raw), 64 * 1024):
            remaining = max_output_bytes - len(output)
            if remaining < 0:
                raise ControlPlaneError("payload_too_large")
            chunk = decoder.decompress(raw[offset : offset + 64 * 1024], remaining + 1)
            output.extend(chunk)
            if len(output) > max_output_bytes or decoder.unconsumed_tail:
                raise ControlPlaneError("payload_too_large")
        remaining = max_output_bytes - len(output)
        tail = decoder.flush(remaining + 1)
        output.extend(tail)
    except ControlPlaneError:
        raise
    except (zlib.error, ValueError, OverflowError) as error:
        raise ControlPlaneError("invalid_compression") from error
    if len(output) > max_output_bytes or not decoder.eof or decoder.unused_data:
        raise ControlPlaneError("invalid_compression")
    return bytes(output)


def _record_pointer_activation(
    session: Session,
    pointer: PublicationPointer,
    version: PublicationVersion,
    *,
    now: datetime,
) -> None:
    """Append the history row for the pointer move that just named ``version``.

    Called in the same transaction, after ``pointer.fence`` advanced, by every
    path that makes a pointer name a publication.
    """

    session.add(
        PublicationPointerHistory(
            history_id=_uuid(),
            stream_key=pointer.stream_key,
            publication_id=version.publication_id,
            season=version.season,
            fence=int(pointer.fence),
            activated_at=now,
        )
    )


def _revoke_pointer_history(
    session: Session,
    stream_key: str,
    publication_ids: Iterable[str],
    *,
    now: datetime,
    fence: int,
) -> None:
    """Stamp ``revoked_at`` on the unrevoked history of withdrawn publications."""

    ids = {publication_id for publication_id in publication_ids if publication_id}
    if not ids:
        return
    session.flush()
    session.execute(
        update(PublicationPointerHistory)
        .where(
            PublicationPointerHistory.stream_key == stream_key,
            PublicationPointerHistory.publication_id.in_(sorted(ids)),
            PublicationPointerHistory.revoked_at.is_(None),
        )
        .values(revoked_at=now, revoked_fence=int(fence))
    )


def _retention_week(cutoff: datetime) -> tuple[int, int]:
    """The ISO ``(year, week)`` of the US/Eastern date a version was cut on."""

    year, week, _weekday = slate_date_for_instant(cutoff).isocalendar()
    return year, week


def publication_withdrawn(publication_id: Any) -> Any:
    """SQL: the publication ``publication_id`` names activated, and every activation was withdrawn.

    A reverted cutover or a same-season rollback revokes a version's
    pointer-history row; a candidate that never activated has none.
    """

    history = PublicationPointerHistory
    return (
        select(history.history_id).where(history.publication_id == publication_id).exists()
        & ~select(history.history_id)
        .where(history.publication_id == publication_id, history.revoked_at.is_(None))
        .exists()
    )


def _assert_rollback_target_not_revoked(
    session: Session,
    stream_key: str,
    target: PublicationVersion,
) -> None:
    """Refuse a rollback target whose every activation was withdrawn."""

    rows = session.execute(
        select(PublicationPointerHistory.revoked_at).where(
            PublicationPointerHistory.stream_key == stream_key,
            PublicationPointerHistory.publication_id == target.publication_id,
        )
    ).all()
    if rows and all(revoked_at is not None for (revoked_at,) in rows):
        raise ControlPlaneError("rollback_unavailable")


def _record_rollback_history(
    session: Session,
    pointer: PublicationPointer,
    restored: PublicationVersion,
    *,
    withdrawn: PublicationVersion,
    source: PublicationVersion,
    now: datetime,
) -> None:
    """Record a rollback's pointer move in the history.

    Only a same-season rollback withdraws (revokes) the version it moves away
    from; moving to another season is a move, not a rejection.  The restored
    clone replaces its source as the season's authority, so the source's row is
    retired and no longer pins retention or serves reads.
    """

    if withdrawn.season == source.season:
        _revoke_pointer_history(
            session,
            pointer.stream_key,
            (withdrawn.publication_id,),
            now=now,
            fence=pointer.fence,
        )
        # A rejected version must not be the next rollback target: a second
        # rollback would clone it into fresh, unrevoked authority.
        pointer.previous_publication_id = None
    session.flush()
    session.execute(
        update(PublicationPointerHistory)
        .where(
            PublicationPointerHistory.stream_key == pointer.stream_key,
            PublicationPointerHistory.publication_id == source.publication_id,
            PublicationPointerHistory.retired_at.is_(None),
        )
        .values(retired_at=now, retired_by=restored.publication_id)
    )
    _record_pointer_activation(session, pointer, restored, now=now)


def _refuse_empty_league_publication(stream: PublicationStream, payload: Any) -> None:
    """A League Complete stream covers every governed team, so an empty row list is never valid."""

    rows = payload.get("rows") if isinstance(payload, Mapping) else payload
    if stream.completeness_rule == "league_complete" and isinstance(rows, list) and not rows:
        raise ControlPlaneError("empty_publication")


def _lock_streams(session: Session, stream_keys: Iterable[str]) -> None:
    """Lock stream rows in sorted key order, before any pointer or version.

    Every multi-stream writer, and ``prune_history``, takes stream locks in this
    one order, so two of them can only queue behind each other.
    """

    keys = sorted(set(stream_keys))
    if keys:
        session.execute(
            select(PublicationStream.stream_key)
            .where(PublicationStream.stream_key.in_(keys))
            .order_by(PublicationStream.stream_key)
            .with_for_update()
        ).all()


def _lock_pointer(session: Session, stream_key: str) -> PublicationPointer | None:
    """Take the stream pointer's row lock; every writer takes it before versions."""

    return session.scalar(
        select(PublicationPointer)
        .where(PublicationPointer.stream_key == stream_key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


#: The stream whose active publication names the season the product reads
#: (``research_season`` follows the same pointer).
PUBLISHED_SEASON_STREAM: Final[str] = "player_game_logs"


def _published_season(session: Session) -> str | None:
    """The season of the active player-game-log publication, if one is bound."""

    return session.scalar(
        select(PublicationVersion.season)
        .join(
            PublicationPointer,
            PublicationPointer.active_publication_id == PublicationVersion.publication_id,
        )
        .where(PublicationPointer.stream_key == PUBLISHED_SEASON_STREAM)
    )


def _reversible_cutover_targets(session: Session) -> set[str]:
    """Publications a still-reversible season cutover would restore.

    A cutover stays reversible while every pointer it recorded keeps its
    post-cutover fence; until then its revert must find each moved stream's
    pre-cutover active and previous publications, so retention keeps them.
    """

    fences = {
        stream_key: int(fence)
        for stream_key, fence in session.execute(
            select(PublicationPointer.stream_key, PublicationPointer.fence)
        )
    }
    targets: set[str] = set()
    for details in session.scalars(select(AuditEvent.details).where(AuditEvent.action == "season.cutover")):
        record = _safe_json_mapping(details)
        recorded = record.get("fences")
        if not isinstance(recorded, Mapping) or any(
            fences.get(str(key), 0) != int(value) for key, value in recorded.items()
        ):
            continue
        for item in record.get("moved") or ():
            if not isinstance(item, Mapping):
                continue
            for key in ("from_publication_id", "from_previous_publication_id"):
                if item.get(key):
                    targets.add(str(item[key]))
    return targets


def _move_pointer_to_candidate(
    session: Session,
    pointer: PublicationPointer,
    candidate: PublicationVersion,
    *,
    current: PublicationVersion | None,
    actor: str,
    reason: str,
    now: datetime,
) -> None:
    """Make a staged candidate the pointer's active publication.

    The caller holds the pointer lock and has validated the candidate.  The
    displaced publication becomes the rollback target, and the move records
    its pointer history and activation evidence in the same transaction.  A
    displaced publication of another season is not superseded: as for a
    season change by composition, it stays its own season's authority.
    """

    pointer.fence = int(pointer.fence) + 1
    candidate.status = "active"
    candidate.fence = int(pointer.fence)
    if current is not None and current.season == candidate.season:
        current.status = "superseded"
    pointer.previous_publication_id = current.publication_id if current is not None else None
    pointer.active_publication_id = candidate.publication_id
    pointer.updated_at = now
    _record_pointer_activation(session, pointer, candidate, now=now)
    session.add(
        PublicationActivation(
            activation_id=_uuid(),
            stream_key=pointer.stream_key,
            publication_id=candidate.publication_id,
            actor=(actor or "operator")[:128],
            reason=reason.strip()[:255],
            fence=int(pointer.fence),
            created_at=now,
        )
    )


def _uuid() -> str:
    return str(uuid.uuid4())


#: Publication families whose windows are one product fact: they promote and
#: roll back together, and a per-stream operation on any of them is refused so
#: an administrative action cannot create a mixed-generation family.  Kept here
#: rather than imported so the control plane stays free of format knowledge.
#: The Rebound Types team streams and the window each one is checked in.
_REBOUND_TEAM_STREAM_WINDOWS = {
    "rebound_types_season": "season",
    "rebound_types_l15": "l15",
}

COUPLED_PUBLICATION_STREAM_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("traditional_opponent_season", "traditional_opponent_l15"),
)


def coupled_left_behind(moving: Iterable[str], left_behind: Mapping[str, str]) -> dict[str, str]:
    """``left_behind`` plus every moving member of a coupled family one of whose members stays."""

    moving = set(moving)
    result = dict(left_behind)
    for family in COUPLED_PUBLICATION_STREAM_FAMILIES:
        members = [key for key in family if key in moving]
        if any(key in result for key in members):
            for key in members:
                result.setdefault(key, "publication_family_coupled")
    return result


@dataclass(frozen=True, slots=True)
class FamilyPromotion:
    """One window's move in an atomic publication-family promotion."""

    stream_key: str
    candidate_publication_id: str
    expected_publication_id: str
    expected_fence: int


class ControlPlaneError(ValueError):
    """A stable, safe reason for a rejected control-plane operation."""

    def __init__(
        self, reason: str, message: str | None = None, *, retry_after_seconds: int | None = None
    ) -> None:
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message or reason)


@dataclass(frozen=True, slots=True)
class _PublicationCandidate:
    """One derived, validated replacement that has not yet been published."""

    encoded: str
    payload: Any
    provenance_ids: set[str]
    authority: Any | None


@dataclass(frozen=True, slots=True)
class SeasonCutover:
    """One season cutover: the plan a dry run reports, or the moves it made.

    ``streams`` lists every enabled stream with its current publication and
    the held candidate of ``season`` it would move to.  ``refusal`` names the
    reason a real cutover would refuse, and is always ``None`` once one ran.
    ``fences`` is every enabled stream's pointer generation after the cutover:
    a revert is allowed only while all of them are unchanged.  ``left_behind``
    names each stream whose candidate stays held on its current publication,
    with the reason; each ``streams`` row says whether its candidate would
    ``move`` or be left behind (``None`` when it has no candidate).
    """

    season: str
    dry_run: bool
    refusal: str | None
    streams: tuple[Mapping[str, Any], ...]
    team_completed_games: tuple[Mapping[str, Any], ...]
    moved: tuple[Mapping[str, Any], ...]
    fences: Mapping[str, int]
    left_behind: tuple[Mapping[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "season": self.season,
            "dry_run": self.dry_run,
            "refusal": self.refusal,
            "leave_behind": [dict(item) for item in self.left_behind],
            "streams": [dict(item) for item in self.streams],
            "team_completed_games": [dict(item) for item in self.team_completed_games],
            "moved": [dict(item) for item in self.moved],
        }

    @property
    def audit_details(self) -> dict[str, Any]:
        """The durable record a revert reads back."""

        return {
            "season": self.season,
            "moved": [dict(item) for item in self.moved],
            "left_behind": [dict(item) for item in self.left_behind],
            "fences": dict(self.fences),
        }


@dataclass(frozen=True, slots=True)
class RepairGroupPromotion:
    """The result of promoting one atomic repair group."""

    group_id: str
    manifest_id: str
    reason: str
    discarded: tuple[Mapping[str, Any], ...]
    published: tuple[Mapping[str, Any], ...]

    @property
    def audit_details(self) -> dict[str, Any]:
        """The operator-facing record of exactly what this repair discarded."""

        return {
            "repair_group_id": self.group_id,
            "manifest_id": self.manifest_id,
            "repair_reason": self.reason,
            "discarded_publications": [dict(item) for item in self.discarded],
            "published_publications": [dict(item) for item in self.published],
        }


@dataclass(frozen=True, slots=True)
class LedgerPublicationComposition:
    """One governed ledger payload staged by an atomic publication batch."""

    stream_key: str
    season: str
    cutoff: datetime
    payload: Any
    provenance: Mapping[str, str | None]
    reason: str = "ledger correction"
    manifest_id: str | None = None
    corrected_provenance: Mapping[str, str] | None = None
    #: The composition job this payload settles, recorded on a hold.
    composition_job_id: str | None = None


class UnresolvedIdentityError(ValueError):
    """Payload evidence names an identity not yet reconciled by governance."""


@dataclass(frozen=True, slots=True)
class CollectorClaims:
    collector_id: str
    audience: str
    environment: str
    scopes: frozenset[str]
    token_id: str
    expires_at: datetime
    owner: str = ""
    providers: frozenset[str] = frozenset()
    surfaces: frozenset[str] = frozenset()


class CollectorLeaseGrant(NamedTuple):
    """Owner/fence pair acquired from the cross-worker lease row."""

    owner: str
    fence: int


@dataclass(frozen=True, slots=True)
class ObservationReceipt:
    observation_id: str
    client_observation_id: str
    checksum: str
    replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "client_observation_id": self.client_observation_id,
            "checksum": self.checksum,
            "replay": self.replay,
        }


@dataclass(frozen=True, slots=True)
class OperatorActionResult:
    """The durable result of one atomic operator mutation."""

    resource: Any
    job: Any
    audit: Any

    @property
    def job_id(self) -> str:
        return str(self.job.job_id)

    def __getattr__(self, name: str) -> Any:
        # Keep the service's historical row-like return ergonomics while the
        # HTTP layer can access the durable job alongside the resource.
        return getattr(self.resource, name)


class _SessionService:
    def __init__(self, engine: Engine, *, clock: Callable[[], datetime] = utcnow) -> None:
        self.engine = engine
        self.clock = clock
        self.session_factory = sessionmaker(bind=engine, expire_on_commit=False)

    def session(self) -> Session:
        return self.session_factory()

    @contextmanager
    def _session_scope(self, session: Session | None = None):
        """Use a caller transaction when supplied, otherwise own one."""

        if session is not None:
            yield session
            return
        with self.session() as owned, owned.begin():
            yield owned


class CollectorTokenService(_SessionService):
    """Issue and validate short-lived, environment-bound collector tokens."""

    def __init__(
        self,
        engine: Engine,
        *,
        environment: str,
        signing_secret: str | bytes | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        super().__init__(engine, clock=clock)
        if environment == "production" and not signing_secret:
            raise ControlPlaneError("signing_secret_required")
        self.environment = environment
        self.signing_secret = (
            signing_secret.encode() if isinstance(signing_secret, str) else signing_secret
        ) or secrets.token_bytes(32)
        self._credential_cipher = Fernet(
            base64.urlsafe_b64encode(hashlib.sha256(self.signing_secret).digest())
        )

    @staticmethod
    def _hash_secret(secret: str, salt: bytes | None = None) -> str:
        salt = salt or secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", secret.encode(), salt, 200_000)
        return f"{base64.urlsafe_b64encode(salt).decode().rstrip('=')}${digest.hex()}"

    @staticmethod
    def _verify_secret(secret: str, encoded: str) -> bool:
        try:
            salt_text, digest = encoded.split("$", 1)
            salt = base64.urlsafe_b64decode(salt_text + "===")
            actual = hashlib.pbkdf2_hmac("sha256", secret.encode(), salt, 200_000).hex()
            return hmac.compare_digest(actual, digest)
        except (ValueError, TypeError):
            return False

    def create_identity(
        self,
        label: str,
        *,
        audience: str = "statsplus-collector",
        scopes: Iterable[str] = (),
        identity_id: str | None = None,
        owner: str = "residential_collector",
        providers: Iterable[str] = (),
        surfaces: Iterable[str] = (),
    ) -> dict[str, str]:
        if not label.strip() or not audience.strip():
            raise ControlPlaneError("invalid_identity")
        scope_set = frozenset(str(scope).strip() for scope in scopes if str(scope).strip())
        owner = str(owner).strip()
        provider_set = frozenset(str(provider).strip() for provider in providers if str(provider).strip())
        surface_set = frozenset(str(surface).strip() for surface in surfaces if str(surface).strip())
        if not owner or not provider_set or not surface_set:
            raise ControlPlaneError("surface_scope_required")
        if (
            len(scope_set) > MAX_SCOPE_COUNT
            or len(provider_set) > MAX_SCOPE_COUNT
            or len(surface_set) > MAX_SCOPE_COUNT
        ):
            raise ControlPlaneError("scope_limit")
        identity_id = identity_id or secrets.token_urlsafe(18)
        secret = secrets.token_urlsafe(32)
        now = self.clock()
        with self.session() as session, session.begin():
            session.add(
                CollectorIdentity(
                    identity_id=identity_id,
                    label=label.strip(),
                    environment=self.environment,
                    audience=audience.strip(),
                    secret_hash=self._hash_secret(secret),
                    scopes=_json(sorted(scope_set)),
                    owner=owner,
                    providers=_json(sorted(provider_set)),
                    surfaces=_json(sorted(surface_set)),
                    created_at=now,
                )
            )
            session.add(CollectorUsage(collector_id=identity_id, window_started_at=now))
        return {"identity_id": identity_id, "secret": secret, "audience": audience.strip()}

    def issue(
        self,
        identity_id: str,
        *,
        scopes: Iterable[str] | None = None,
        providers: Iterable[str] | None = None,
        surfaces: Iterable[str] | None = None,
        ttl_seconds: int = 300,
    ) -> str:
        if not 1 <= ttl_seconds <= 900:
            raise ControlPlaneError("invalid_token_ttl")
        now = self.clock()
        with self.session() as session, session.begin():
            identity = session.get(CollectorIdentity, identity_id)
            if (
                identity is None
                or identity.revoked_at is not None
                or identity.environment != self.environment
            ):
                raise ControlPlaneError("identity_revoked")
            allowed = frozenset(json.loads(identity.scopes))
            requested = allowed if scopes is None else frozenset(str(s).strip() for s in scopes)
            if not requested <= allowed:
                raise ControlPlaneError("scope_denied")
            allowed_providers = frozenset(json.loads(identity.providers or "[]"))
            allowed_surfaces = frozenset(json.loads(identity.surfaces or "[]"))
            requested_providers = (
                allowed_providers
                if providers is None
                else frozenset(str(provider).strip() for provider in providers if str(provider).strip())
            )
            requested_surfaces = (
                allowed_surfaces
                if surfaces is None
                else frozenset(str(surface).strip() for surface in surfaces if str(surface).strip())
            )
            if not requested_providers or not requested_surfaces:
                raise ControlPlaneError("surface_scope_required")
            if not requested_providers <= allowed_providers or not requested_surfaces <= allowed_surfaces:
                raise ControlPlaneError("scope_denied")
            token_id = secrets.token_urlsafe(18)
            claims = {
                "sub": identity_id,
                "aud": identity.audience,
                "env": self.environment,
                "scope": sorted(requested),
                "iat": int(_aware(now).timestamp()),
                "exp": int((_aware(now) + timedelta(seconds=ttl_seconds)).timestamp()),
                "jti": token_id,
                "owner": identity.owner,
                "providers": sorted(requested_providers),
                "surfaces": sorted(requested_surfaces),
            }
            body = self._encode(claims)
            _add_audit(
                session,
                actor=identity_id,
                action="collector.token_issued",
                resource=identity_id,
                reason="token_issued",
                details={
                    "token_id": token_id,
                    "scopes": sorted(requested),
                    "providers": sorted(requested_providers),
                    "surfaces": sorted(requested_surfaces),
                },
                created_at=now,
            )
            return body + "." + self._sign(body)

    def issue_for_secret(
        self,
        identity_id: str,
        secret: str,
        *,
        scopes: Iterable[str] | None = None,
        providers: Iterable[str] | None = None,
        surfaces: Iterable[str] | None = None,
        ttl_seconds: int = 300,
    ) -> str:
        """Issue a token after proving possession of the machine secret.

        The current secret and a non-expired rotated secret are both accepted
        during the configured overlap window.  The secret is never included
        in a token, receipt, log, or database row in plaintext.
        """
        now = _aware(self.clock())
        with self.session() as session:
            identity = session.get(CollectorIdentity, identity_id)
            if identity is None or identity.revoked_at is not None:
                raise ControlPlaneError("identity_revoked")
            current = self._verify_secret(secret, identity.secret_hash)
            previous = (
                identity.previous_secret_hash is not None
                and identity.previous_secret_expires_at is not None
                and _aware(identity.previous_secret_expires_at) > now
                and self._verify_secret(secret, identity.previous_secret_hash)
            )
            if not current and not previous:
                raise ControlPlaneError("invalid_identity_secret")
        return self.issue(
            identity_id, scopes=scopes, providers=providers, surfaces=surfaces, ttl_seconds=ttl_seconds
        )

    def _encode(self, claims: Mapping[str, Any]) -> str:
        raw = json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    def _sign(self, body: str, key: bytes | None = None) -> str:
        return (
            base64.urlsafe_b64encode(
                hmac.new(key or self.signing_secret, body.encode(), hashlib.sha256).digest()
            )
            .decode()
            .rstrip("=")
        )

    def validate(
        self,
        token: str,
        *,
        required_scope: str | None = None,
        audience: str | None = None,
        consume: bool = False,
    ) -> CollectorClaims:
        try:
            body, signature = token.split(".", 1)
            raw = base64.urlsafe_b64decode(body + "===")
            payload = json.loads(raw)
            identity_id = str(payload["sub"])
            token_id = str(payload["jti"])
            expires = datetime.fromtimestamp(int(payload["exp"]), UTC)
        except (ValueError, KeyError, TypeError, json.JSONDecodeError, UnicodeError, OverflowError) as error:
            raise ControlPlaneError("invalid_token") from error
        if not hmac.compare_digest(signature, self._sign(body)):
            raise ControlPlaneError("invalid_token")
        now = _aware(self.clock())
        with self.session() as session, session.begin():
            identity = session.get(CollectorIdentity, identity_id)
            if identity is None or identity.revoked_at is not None:
                raise ControlPlaneError("identity_revoked")
            valid = identity.environment == payload.get("env") == self.environment
            valid = valid and (audience is None or payload.get("aud") == audience)
            valid = valid and hmac.compare_digest(str(payload.get("aud", "")), identity.audience)
            valid = valid and (expires > now)
            if not valid:
                raise ControlPlaneError("invalid_token")
            scopes = frozenset(str(item) for item in payload.get("scope", ()))
            if not scopes <= frozenset(json.loads(identity.scopes)):
                raise ControlPlaneError("scope_denied")
            if required_scope and required_scope not in scopes:
                raise ControlPlaneError("scope_denied")
            if consume:
                if session.get(CollectorTokenReplay, token_id) is not None:
                    raise ControlPlaneError("token_replayed")
                session.add(
                    CollectorTokenReplay(token_id=token_id, collector_id=identity_id, expires_at=expires)
                )
            identity.last_seen_at = now
            try:
                token_providers = frozenset(str(item) for item in payload["providers"])
                token_surfaces = frozenset(str(item) for item in payload["surfaces"])
                token_owner = str(payload["owner"])
            except (KeyError, TypeError, ValueError) as error:
                raise ControlPlaneError("invalid_token") from error
            if (
                not token_owner
                or token_owner != identity.owner
                or not token_providers
                or not token_providers <= frozenset(json.loads(identity.providers or "[]"))
                or not token_surfaces
                or not token_surfaces <= frozenset(json.loads(identity.surfaces or "[]"))
            ):
                raise ControlPlaneError("scope_denied")
            _add_audit(
                session,
                actor=identity_id,
                action="collector.token_used",
                resource=identity_id,
                reason="token_used",
                details={"token_id": token_id, "required_scope": required_scope, "consume": bool(consume)},
                created_at=now,
            )
        return CollectorClaims(
            identity_id,
            str(payload["aud"]),
            self.environment,
            scopes,
            token_id,
            expires,
            token_owner,
            token_providers,
            token_surfaces,
        )

    def revoke(self, identity_id: str, *, session: Session | None = None) -> CollectorIdentity:
        with self._session_scope(session) as session:
            identity = session.get(CollectorIdentity, identity_id)
            if identity is None:
                raise ControlPlaneError("identity_not_found")
            identity.revoked_at = self.clock()
            _add_audit(
                session,
                actor="operator",
                action="collector.revoked",
                resource=identity_id,
                reason="collector_revoked",
                details={"identity_id": identity_id},
                created_at=identity.revoked_at,
            )
            return identity

    def report_status(
        self,
        claims: CollectorClaims,
        *,
        release_version: str,
        release_checksum: str,
        state: str = "running",
        reason: str = "release_report",
    ) -> CollectorIdentity:
        """Persist bounded release evidence reported by the authenticated machine."""

        version = str(release_version).strip()
        checksum = str(release_checksum).strip().lower()
        state = str(state).strip().lower()
        reason = str(reason).strip().lower()
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+\-]{0,63}", version) is None
            or re.fullmatch(r"[0-9a-f]{64}", checksum) is None
            or state not in {"running", "no_work", "complete", "retry", "non_retryable", "busy"}
            or re.fullmatch(r"[a-z][a-z0-9_]{0,79}", reason) is None
        ):
            raise ControlPlaneError("invalid_release_status")
        now = self.clock()
        with self.session() as session, session.begin():
            identity = session.scalar(
                select(CollectorIdentity)
                .where(
                    CollectorIdentity.identity_id == claims.collector_id,
                )
                .with_for_update()
            )
            if identity is None or not _identity_matches_claims(identity, claims):
                raise ControlPlaneError("invalid_token")
            identity.release_version = version
            identity.release_checksum = checksum
            identity.last_seen_at = now
            prior = session.scalar(
                select(CollectorStatusTransition)
                .where(
                    CollectorStatusTransition.collector_id == claims.collector_id,
                )
                .order_by(CollectorStatusTransition.created_at.desc())
                .limit(1)
            )
            transition_reason = (
                "recovery"
                if state in {"complete", "no_work"}
                and prior is not None
                and prior.state in {"retry", "non_retryable", "busy"}
                else reason
            )
            session.add(
                CollectorStatusTransition(
                    transition_id=_uuid(),
                    collector_id=claims.collector_id,
                    state=state,
                    reason=transition_reason,
                    release_version=version,
                    release_checksum=checksum,
                    created_at=now,
                )
            )
            return identity

    def rotate(
        self, identity_id: str, *, overlap_seconds: int = 3600, session: Session | None = None
    ) -> dict[str, str]:
        if overlap_seconds < 0:
            raise ControlPlaneError("invalid_rotation_window")
        secret = secrets.token_urlsafe(32)
        now = self.clock()
        with self._session_scope(session) as session:
            identity = session.get(CollectorIdentity, identity_id)
            if identity is None or identity.revoked_at is not None:
                raise ControlPlaneError("identity_revoked")
            identity.previous_secret_hash = identity.secret_hash
            identity.previous_secret_expires_at = _aware(now) + timedelta(seconds=overlap_seconds)
            identity.secret_hash = self._hash_secret(secret)
            delivery_id = _uuid()
            session.add(
                CredentialDelivery(
                    delivery_id=delivery_id,
                    identity_id=identity_id,
                    encrypted_secret=self._credential_cipher.encrypt(secret.encode()).decode(),
                    created_at=now,
                    expires_at=_aware(now) + timedelta(hours=24),
                )
            )
            _add_audit(
                session,
                actor="operator",
                action="collector.rotated",
                resource=identity_id,
                reason="collector_rotated",
                details={
                    "identity_id": identity_id,
                    "delivery_id": delivery_id,
                    "overlap_seconds": int(overlap_seconds),
                },
                created_at=now,
            )
        return {"identity_id": identity_id, "secret": secret, "delivery_id": delivery_id}

    def retrieve_delivery(self, delivery_id: str) -> dict[str, str]:
        """Legacy in-process retrieval used by the deployment channel.

        The HTTP admin endpoint deliberately calls :meth:`delivery_metadata`;
        plaintext replacement secrets are only returned by the
        machine-authenticated claim endpoint.
        """

        now = _aware(self.clock())
        with self.session() as session, session.begin():
            delivery = session.get(CredentialDelivery, delivery_id)
            if delivery is None or delivery.retrieved_at is not None or _aware(delivery.expires_at) <= now:
                raise ControlPlaneError("credential_delivery_unavailable")
            try:
                secret = self._credential_cipher.decrypt(delivery.encrypted_secret.encode()).decode()
            except (FernetInvalidToken, UnicodeDecodeError) as error:
                raise ControlPlaneError("credential_delivery_unavailable") from error
            delivery.retrieved_at = now
            return {"delivery_id": delivery_id, "identity_id": delivery.identity_id, "secret": secret}

    def delivery_metadata(self, delivery_id: str) -> dict[str, Any]:
        """Return safe delivery state without decrypting a replacement secret."""

        with self.session() as session:
            delivery = session.get(CredentialDelivery, delivery_id)
            if delivery is None:
                raise ControlPlaneError("credential_delivery_unavailable")
            return {
                "delivery_id": delivery.delivery_id,
                "identity_id": delivery.identity_id,
                "expires_at": _iso(delivery.expires_at),
                "retrieved": delivery.retrieved_at is not None,
            }

    def claim_delivery(self, delivery_id: str, *, collector_id: str, presented_secret: str) -> dict[str, str]:
        """Deliver one replacement only to the rotated machine.

        The old secret remains valid only for the explicit overlap window and
        is the proof that the caller controls the machine identity.  Admin
        reads never decrypt this record.
        """

        now = _aware(self.clock())
        with self.session() as session, session.begin():
            delivery = session.get(CredentialDelivery, delivery_id)
            if delivery is None or delivery.retrieved_at is not None or _aware(delivery.expires_at) <= now:
                raise ControlPlaneError("credential_delivery_unavailable")
            if delivery.identity_id != collector_id:
                raise ControlPlaneError("credential_delivery_unavailable")
            identity = session.get(CollectorIdentity, collector_id)
            if identity is None or identity.revoked_at is not None:
                raise ControlPlaneError("identity_revoked")
            current = self._verify_secret(presented_secret, identity.secret_hash)
            previous = (
                identity.previous_secret_hash is not None
                and identity.previous_secret_expires_at is not None
                and _aware(identity.previous_secret_expires_at) > now
                and self._verify_secret(presented_secret, identity.previous_secret_hash)
            )
            if not current and not previous:
                raise ControlPlaneError("invalid_identity_secret")
            try:
                secret = self._credential_cipher.decrypt(delivery.encrypted_secret.encode()).decode()
            except (FernetInvalidToken, UnicodeDecodeError) as error:
                raise ControlPlaneError("credential_delivery_unavailable") from error
            delivery.retrieved_at = now
            _add_audit(
                session,
                actor=collector_id,
                action="collector.credential_claimed",
                resource=delivery_id,
                reason="credential_claimed",
                details={"delivery_id": delivery_id, "identity_id": collector_id},
                created_at=now,
            )
            return {"delivery_id": delivery_id, "identity_id": collector_id, "secret": secret}


class CollectionControlService(_SessionService):
    """Manage active seasons, bootstrap requests, catalogs, and manifests."""

    def __init__(
        self,
        engine: Engine,
        *,
        environment: str = "testing",
        clock: Callable[[], datetime] = utcnow,
        min_event_catalog_games: int | None = None,
        min_event_catalog_teams: int | None = None,
        min_athlete_catalog_identities: int | None = None,
    ) -> None:
        super().__init__(engine, clock=clock)
        self.environment = environment.strip() or "testing"
        # Floors are structural guards only.  Completeness is proven below by
        # exact equality with governed Event/Athlete Catalog identities; no
        # environment variable or guessed provider volume can assert a whole
        # season.
        self.min_event_catalog_games = max(1, int(min_event_catalog_games or 1))
        self.min_event_catalog_teams = max(2, min(30, int(min_event_catalog_teams or 30)))
        self.min_athlete_catalog_identities = max(1, int(min_athlete_catalog_identities or 1))
        if (
            self.min_event_catalog_games > MAX_EVENT_CATALOG_GAMES
            or self.min_athlete_catalog_identities > MAX_ATHLETE_CATALOG_IDENTITIES
        ):
            raise ControlPlaneError("invalid_catalog_bounds")

    @staticmethod
    def _governed_event_ids(session: Session, season: str) -> set[str]:
        """Return the canonical regular-season schedule identities."""

        rows = session.scalars(
            select(EventCatalogEntry).where(
                EventCatalogEntry.season == season,
                EventCatalogEntry.classification == "Regular Season",
            )
        ).all()
        return {str(row.nba_game_id) for row in rows}

    @staticmethod
    def _governed_athlete_ids(session: Session, season: str) -> set[str]:
        """Return identities registered for the governed season roster."""

        rows = session.scalars(
            select(AthleteCatalog.player_id).where(
                AthleteCatalog.season == season,
                AthleteCatalog.is_active_for_season.is_(True),
            )
        ).all()
        return {str(row) for row in rows}

    @staticmethod
    def _catalog_payload_ids(payload: Any, catalog_type: str) -> set[str]:
        rows = _catalog_rows(payload, catalog_type=catalog_type) or []
        result: set[str] = set()
        for row in rows:
            if isinstance(row, Mapping):
                value = row.get(
                    "nba_game_id" if catalog_type == "event" else "player_id",
                    row.get("game_id" if catalog_type == "event" else "id"),
                )
            else:
                value = row
            if value not in (None, ""):
                result.add(str(value).strip())
        return result

    def _catalog_complete_against_governed_evidence(
        self,
        session: Session,
        payload: Any,
        catalog_type: str,
        season: str,
    ) -> bool:
        active = session.get(ActiveSeason, season)
        if active is None or active.status != "active" or active.phase != "Regular Season":
            return False
        governed = (
            self._governed_event_ids(session, season)
            if catalog_type == "event"
            else self._governed_athlete_ids(session, season)
        )
        if not governed:
            return False
        supplied = self._catalog_payload_ids(payload, catalog_type)
        return supplied == governed

    @staticmethod
    def _catalog_tombstones(payload: Any) -> set[str]:
        if not isinstance(payload, Mapping):
            return set()
        values = payload.get("tombstones", ())
        if not isinstance(values, (list, tuple, set, frozenset)):
            return set()
        return {str(value).strip() for value in values if str(value).strip()}

    @staticmethod
    def _catalog_team_id(value: Any) -> int:
        candidate = value
        if isinstance(candidate, Mapping):
            candidate = candidate.get("team_id", candidate.get("id"))
        try:
            team_id = int(candidate)
        except (TypeError, ValueError):
            code = canonical_nba_team_abbreviation(candidate)
            team_id = NBA_TRICODE_TO_TEAM_ID.get(code, 0)
        if str(team_id) not in NBA_TEAM_IDS:
            raise ValueError("canonical team ID required")
        return team_id

    @classmethod
    def _catalog_team_tricode(cls, value: Any, *, team_id: int) -> str:
        candidate = value
        if isinstance(candidate, Mapping):
            candidate = candidate.get("tricode", candidate.get("abbreviation", candidate.get("team")))
        code = canonical_nba_team_abbreviation(candidate)
        if code not in NBA_TEAM_TRICODES:
            code = NBA_TEAM_ID_TO_TRICODE.get(str(team_id), "")
        if code not in NBA_TEAM_TRICODES:
            raise ValueError("canonical team tricode required")
        return code

    @staticmethod
    def _catalog_event_id(row: Mapping[str, Any]) -> str:
        value = row.get("nba_game_id", row.get("game_id", row.get("id")))
        if value in (None, ""):
            raise ValueError("event identity required")
        return str(value).strip()

    @classmethod
    def _catalog_completed_ids(cls, payload: Any) -> set[str]:
        rows = _catalog_rows(payload, catalog_type="event") or []
        completed: set[str] = set()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            identity = cls._catalog_event_id(row)
            if is_completed_non_postponed_event(row):
                completed.add(identity)
        return completed

    @staticmethod
    def _catalog_team_name(value: Any) -> str:
        # The column is NOT NULL: a missing name is stored blank, never "None".
        return "" if value is None else str(value).strip()[:128]

    @classmethod
    def _upsert_event_catalog_row(
        cls, session: Session, season: str, row: Mapping[str, Any], now: datetime
    ) -> str:
        game_id = cls._catalog_event_id(row)
        home_id = cls._catalog_team_id(row.get("home_team_id", row.get("home_team")))
        away_id = cls._catalog_team_id(row.get("away_team_id", row.get("away_team")))
        if home_id == away_id:
            raise ValueError("distinct event teams required")
        home_value = row.get("home_team_tricode", row.get("home_tricode", row.get("home_team")))
        away_value = row.get("away_team_tricode", row.get("away_tricode", row.get("away_team")))
        scheduled = row.get("scheduled_at", row.get("date", row.get("game_date")))
        scheduled_at = _parse_datetime(str(scheduled))
        status = str(row.get("status", row.get("status_text", "Scheduled"))).strip()
        status_code = row.get("status_code")
        try:
            status_code = int(status_code) if status_code not in (None, "") else None
        except (TypeError, ValueError):
            status_code = None
        event_state = {
            "status": status,
            "status_code": status_code,
            "completed": row.get("completed"),
            "is_postponed": row.get("is_postponed"),
            "postponed_status": row.get("postponed_status"),
            "postponement_evidence": row.get("postponement_evidence"),
        }
        standalone_postponed = row.get("is_postponed") is True
        postponed_status = row.get("postponed_status")
        postponement_evidence = row.get("postponement_evidence")
        if standalone_postponed:
            postponed_status = postponed_status or "postponed"
            postponement_evidence = postponement_evidence or {"is_postponed": True}
        if is_completed_non_postponed_event(event_state) or is_final_event(event_state):
            status = "Final"
            status_code = 3
        existing = session.get(EventCatalogEntry, game_id)
        values = {
            "season": season,
            "home_team_id": home_id,
            "home_team_name": cls._catalog_team_name(row.get("home_team_name", home_value)),
            "home_team_tricode": cls._catalog_team_tricode(home_value, team_id=home_id),
            "away_team_id": away_id,
            "away_team_name": cls._catalog_team_name(row.get("away_team_name", away_value)),
            "away_team_tricode": cls._catalog_team_tricode(away_value, team_id=away_id),
            "scheduled_at": scheduled_at,
            "status_text": status[:128],
            "status_code": status_code,
            "postponed_status": postponed_status,
            "postponement_evidence": _json(postponement_evidence)
            if isinstance(postponement_evidence, (dict, list))
            else postponement_evidence,
            "classification": "Regular Season",
            "last_seen_at": now,
        }
        if existing is None:
            session.add(
                EventCatalogEntry(
                    nba_game_id=game_id,
                    first_seen_at=now,
                    **values,
                )
            )
        else:
            for key, value in values.items():
                setattr(existing, key, value)
            if existing.first_seen_at is None:
                existing.first_seen_at = now
        return game_id

    @staticmethod
    def _catalog_position(value: Any) -> str | None:
        """Keep a Position group; anything else is no Position."""

        return value if value in POSITION_GROUPS else None

    @staticmethod
    def _upsert_athlete_catalog_row(
        session: Session, season: str, row: Mapping[str, Any], now: datetime
    ) -> str:
        value = row.get("player_id", row.get("id", row.get("identity_id")))
        try:
            player_id = int(value)
        except (TypeError, ValueError) as error:
            raise ValueError("athlete identity required") from error
        team_id = CollectionControlService._catalog_team_id(
            row.get("team_id", row.get("team", row.get("tricode")))
        )
        existing = session.get(AthleteCatalog, (season, player_id))
        values = {
            "display_name": str(row.get("display_name", row.get("name", player_id))).strip()[:255],
            "roster_status": str(row.get("status", row.get("roster_status", "active"))).strip()[:16],
            "is_active": str(row.get("status", "active")).strip().lower()
            not in {"inactive", "waived", "tombstone"},
            "is_active_for_season": str(row.get("status", "active")).strip().lower()
            not in {"inactive", "waived", "tombstone"},
            "team_id": team_id,
            "team_name": str(row.get("team_name", row.get("team", team_id))).strip()[:255],
            "team_abbreviation": CollectionControlService._catalog_team_tricode(
                row.get("team_abbreviation", row.get("tricode", row.get("team"))),
                team_id=team_id,
            ),
            # Overwritten on every refresh, so a relabel follows NBA.com.  An
            # override wins even over a collector built before it existed.
            "position": POSITION_OVERRIDES.get(
                player_id, CollectionControlService._catalog_position(row.get("position"))
            ),
            "published_at": now,
        }
        if existing is None:
            session.add(AthleteCatalog(season=season, player_id=player_id, **values))
        else:
            for key, item in values.items():
                setattr(existing, key, item)
        return str(player_id)

    def _supersede_changed_collection_state(
        self, session: Session, *, season: str, cutoff: datetime, now: datetime
    ) -> None:
        manifests = session.scalars(
            select(CollectionManifest).where(
                CollectionManifest.season == season,
                CollectionManifest.cutoff == cutoff,
                CollectionManifest.status == "active",
            )
        ).all()
        manifest_ids = [row.manifest_id for row in manifests]
        for row in manifests:
            row.status, row.superseded_at = "superseded", now
        if manifest_ids:
            cycles = session.scalars(
                select(CollectionCycle).where(
                    CollectionCycle.manifest_id.in_(manifest_ids),
                    CollectionCycle.status != "superseded",
                )
            ).all()
            for cycle in cycles:
                cycle.status, cycle.superseded_at = "superseded", now

    def _reconcile_catalog(
        self, session: Session, *, request: BootstrapRequest, payload: Any, now: datetime
    ) -> bool:
        """Reconcile one validated complete snapshot without destructive gaps."""

        catalog_type = request.catalog_type
        rows = _catalog_rows(payload, catalog_type=catalog_type) or []
        supplied = self._catalog_payload_ids(payload, catalog_type)
        tombstones = self._catalog_tombstones(payload)
        complete_snapshot = isinstance(payload, Mapping) and payload.get("complete_snapshot") is True
        current = (
            self._governed_event_ids(session, request.season)
            if catalog_type == "event"
            else self._governed_athlete_ids(session, request.season)
        )
        missing = current - supplied
        if tombstones & supplied or tombstones - current != set():
            raise ValueError("invalid catalog tombstones")
        if (
            catalog_type == "athlete"
            and complete_snapshot
            and not tombstones
            and len(missing) <= len(current) * MAX_IMPLICIT_ATHLETE_TOMBSTONE_SHARE
        ):
            tombstones = missing
        if missing and (not complete_snapshot or tombstones != missing):
            return False
        if tombstones and (not complete_snapshot or tombstones != missing):
            return False
        if not current and not complete_snapshot:
            return False
        previous_ids = set(current)
        previous_completed: set[str] = set()
        if catalog_type == "event" and current:
            for event in session.scalars(
                select(EventCatalogEntry).where(
                    EventCatalogEntry.season == request.season,
                    EventCatalogEntry.classification == "Regular Season",
                )
            ):
                postponement_evidence = event.postponement_evidence
                if isinstance(postponement_evidence, str):
                    with suppress(json.JSONDecodeError):
                        postponement_evidence = json.loads(postponement_evidence)
                if is_completed_non_postponed_event(
                    {
                        "status_text": event.status_text,
                        "status_code": event.status_code,
                        "postponed_status": event.postponed_status,
                        "postponement_evidence": postponement_evidence,
                    }
                ):
                    previous_completed.add(event.nba_game_id)
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError("catalog row required")
            if catalog_type == "event":
                self._upsert_event_catalog_row(session, request.season, row, now)
            else:
                self._upsert_athlete_catalog_row(session, request.season, row, now)
        if missing:
            if catalog_type == "event":
                for game_id in sorted(missing):
                    event = session.get(EventCatalogEntry, game_id)
                    if event is not None:
                        event.classification = "Tombstone"
                        event.status_text = "Canceled"
                        event.last_seen_at = now
            else:
                for player_id in sorted(missing):
                    athlete = session.get(AthleteCatalog, (request.season, int(player_id)))
                    if athlete is not None:
                        athlete.is_active = False
                        athlete.is_active_for_season = False
                        athlete.roster_status = "tombstone"
                        athlete.published_at = now
        changed_set = previous_ids != supplied
        completed_changed = catalog_type == "event" and previous_completed != self._catalog_completed_ids(
            payload
        )
        if catalog_type == "event" and (changed_set or completed_changed):
            self._supersede_changed_collection_state(
                session,
                season=request.season,
                cutoff=request.cutoff,
                now=now,
            )
        self._advance_catalog_freshness_sidecar(
            session,
            season=request.season,
            catalog_type=catalog_type,
            now=now,
        )
        return True

    @staticmethod
    def _advance_catalog_freshness_sidecar(
        session: Session,
        *,
        season: str,
        catalog_type: str,
        now: datetime,
    ) -> None:
        """Publish governed catalog success through canonical read metadata."""

        if catalog_type == "event":
            row_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(EventCatalogEntry)
                    .where(EventCatalogEntry.season == season)
                )
                or 0
            )
            freshness = session.get(EventCatalogRefresh, season)
            if freshness is None:
                freshness = EventCatalogRefresh(season=season)
                session.add(freshness)
            freshness.last_attempt_at = now
            freshness.last_success_at = now
            freshness.failure_summary = None
            freshness.event_count = row_count
            return

        row_count = int(
            session.scalar(
                select(func.count()).select_from(AthleteCatalog).where(AthleteCatalog.season == season)
            )
            or 0
        )
        freshness = session.get(AthleteCatalogFreshness, season)
        if freshness is None:
            freshness = AthleteCatalogFreshness(season=season, updated_at=now)
            session.add(freshness)
        freshness.last_success_at = now
        freshness.last_success_row_count = row_count
        freshness.last_failure_summary = None
        freshness.updated_at = now

    def activate_season(
        self, season: str, *, actor: str, cutoff: datetime | None = None, session: Session | None = None
    ) -> ActiveSeason:
        if not _valid_season(season):
            raise ControlPlaneError("invalid_season")
        now = self.clock()
        with self._session_scope(session) as session:
            session.query(ActiveSeason).filter(ActiveSeason.status == "active").update({"status": "inactive"})
            row = session.get(ActiveSeason, season)
            if row is None:
                row = ActiveSeason(
                    season=season,
                    phase="Regular Season",
                    status="active",
                    activated_at=now,
                    activated_by=actor,
                )
                session.add(row)
            else:
                row.status, row.activated_at, row.activated_by = "active", now, actor
            row.cutoff = cutoff
        return row

    def create_bootstrap_request(
        self,
        season: str,
        catalog_type: str,
        *,
        cutoff: datetime,
        ttl_hours: int = 24,
        session: Session | None = None,
    ) -> BootstrapRequest:
        if catalog_type not in {"event", "athlete"} or not _valid_season(season):
            raise ControlPlaneError("invalid_bootstrap")
        if ttl_hours <= 0 or ttl_hours > 168:
            raise ControlPlaneError("invalid_bootstrap_expiry")
        now = self.clock()
        with self._session_scope(session) as session:
            active = session.get(ActiveSeason, season)
            if active is None or active.status != "active":
                raise ControlPlaneError("season_not_active")
            row = BootstrapRequest(
                request_id=_uuid(),
                season=season,
                catalog_type=catalog_type,
                cutoff=_aware(cutoff),
                status="pending",
                expires_at=_aware(now) + timedelta(hours=ttl_hours),
                created_at=now,
            )
            session.add(row)
        return row

    def record_identity_unresolved(
        self, *, season: str, kind: str, reason: str = "identity_unresolved", details: Mapping[str, Any] = ()
    ) -> ReconciliationItem:
        """Append/dedupe bounded reconciliation evidence before rejecting work."""

        safe = {
            str(key)[:64]: str(value)[:256]
            for key, value in dict(details).items()
            if str(key)[:64] not in {"secret", "token", "payload"}
        }
        dedupe_key = _checksum(
            _json(
                {
                    "season": season,
                    "kind": kind[:64],
                    "reason": reason[:64],
                    "details": safe,
                }
            )
        )[:128]
        with self.session() as session, session.begin():
            row = session.scalar(
                select(ReconciliationItem).where(ReconciliationItem.dedupe_key == dedupe_key)
            )
            if row is None:
                row = ReconciliationItem(
                    item_id=_uuid(),
                    season=season,
                    kind=kind[:64],
                    reason=reason[:64],
                    details=_json(safe),
                    dedupe_key=dedupe_key,
                    created_at=self.clock(),
                )
                session.add(row)
            return row

    def reconcile_fallback_evidence(
        self, *, season: str, game_id: str, missing_families: tuple[str, ...]
    ) -> ReconciliationItem | None:
        """Keep one item per fallback game naming the evidence it still lacks; resolve it once none is missing."""

        dedupe_key = _checksum(_json({"season": season, "kind": FALLBACK_EVIDENCE_KIND, "game_id": game_id}))[
            :128
        ]
        with self.session() as session, session.begin():
            row = session.scalar(
                select(ReconciliationItem).where(ReconciliationItem.dedupe_key == dedupe_key)
            )
            if not missing_families:
                if row is not None and row.status == "open":
                    row.status, row.resolved_at = "resolved", self.clock()
                return row
            details = _json({"game_id": game_id, "missing_families": ",".join(missing_families)})
            if row is None:
                row = ReconciliationItem(
                    item_id=_uuid(),
                    season=season,
                    kind=FALLBACK_EVIDENCE_KIND,
                    reason="evidence_incomplete",
                    dedupe_key=dedupe_key,
                    created_at=self.clock(),
                )
                session.add(row)
            row.details, row.status, row.resolved_at = details, "open", None
            return row

    def reconcile_box_score_differences(
        self, *, season: str, game_id: str, differences: tuple[Mapping[str, Any], ...]
    ) -> None:
        """Keep one open item per game, player and stat the provider and NBA's box score differ on.

        Items of the game that no longer differ are resolved.
        """

        now = self.clock()
        current = {
            _checksum(
                _json(
                    {
                        "season": season,
                        "kind": BOX_SCORE_DIFFERENCE_KIND,
                        "game_id": game_id,
                        "player_id": difference["player_id"],
                        "stat": difference["stat"],
                    }
                )
            )[:128]: difference
            for difference in differences
        }
        with self.session() as session, session.begin():
            for row in session.scalars(
                select(ReconciliationItem).where(
                    ReconciliationItem.kind == BOX_SCORE_DIFFERENCE_KIND,
                    ReconciliationItem.season == season,
                    ReconciliationItem.status == "open",
                )
            ):
                if row.dedupe_key not in current and json.loads(row.details).get("game_id") == game_id:
                    row.status, row.resolved_at = "resolved", now
            for dedupe_key, difference in current.items():
                row = session.scalar(
                    select(ReconciliationItem).where(ReconciliationItem.dedupe_key == dedupe_key)
                )
                if row is None:
                    row = ReconciliationItem(
                        item_id=_uuid(),
                        season=season,
                        kind=BOX_SCORE_DIFFERENCE_KIND,
                        reason="box_score_mismatch",
                        dedupe_key=dedupe_key,
                        created_at=now,
                    )
                    session.add(row)
                row.details = _json({**difference, "game_id": game_id, "last_seen": _aware(now).isoformat()})
                row.status, row.resolved_at = "open", None

    def open_box_score_differences(self, *, season: str | None = None) -> list[dict[str, Any]]:
        """Open box-score differences, oldest first."""

        query = select(ReconciliationItem).where(
            ReconciliationItem.kind == BOX_SCORE_DIFFERENCE_KIND, ReconciliationItem.status == "open"
        )
        if season is not None:
            query = query.where(ReconciliationItem.season == season)
        with self.session() as session:
            return [
                {
                    "season": row.season,
                    **json.loads(row.details),
                    "first_seen": _aware(row.created_at).isoformat(),
                }
                for row in session.scalars(
                    query.order_by(ReconciliationItem.created_at, ReconciliationItem.details)
                )
            ]

    def publish_catalog(
        self,
        request_id: str,
        payload: Any,
        *,
        version: str,
        checksum: str | None = None,
        expires_at: datetime | None = None,
        session: Session | None = None,
    ) -> CatalogPublication:
        encoded = _json(payload)
        computed_checksum = _checksum(encoded)
        if checksum is not None and not hmac.compare_digest(str(checksum), computed_checksum):
            raise ControlPlaneError("checksum_mismatch")
        checksum = computed_checksum
        if not str(version).strip() or len(str(version)) > 128:
            raise ControlPlaneError("invalid_catalog_version")
        now = self.clock()
        with self._session_scope(session) as session:
            request = session.get(BootstrapRequest, request_id)
            if request is None:
                raise ControlPlaneError("bootstrap_not_found")
            if request.status != "pending" or _aware(request.expires_at) <= _aware(now):
                request.status = "expired" if request.status == "pending" else request.status
                raise ControlPlaneError("bootstrap_expired")
            active = session.scalar(
                select(ActiveSeason)
                .where(
                    ActiveSeason.season == request.season,
                )
                .with_for_update()
            )
            if active is None or active.status != "active" or active.phase != "Regular Season":
                raise ControlPlaneError("season_not_active")
            try:
                _validate_catalog_payload(
                    payload,
                    request.catalog_type,
                    # Shape validation is deliberately permissive enough to
                    # retain an incomplete publication.  Exact whole-season
                    # completeness is decided only against governed rows
                    # immediately below.
                    min_event_games=1,
                    min_event_teams=2,
                    min_athlete_identities=1,
                )
                if request.catalog_type == "athlete":
                    event = self._latest_catalog_in_session(
                        session,
                        request.season,
                        "event",
                        cutoff=request.cutoff,
                        now=now,
                    )
                    if event is None or not event.complete:
                        raise ValueError("event evidence required")
                    required_ids = _required_athlete_ids(event.payload)
                    catalog_ids = _catalog_identity_ids(payload)
                    if not required_ids <= catalog_ids:
                        self.record_identity_unresolved(
                            season=request.season,
                            kind="athlete_catalog",
                            details={
                                "catalog_type": request.catalog_type,
                                "request_id": request.request_id,
                                "missing_count": len(required_ids - catalog_ids),
                            },
                        )
                        raise ControlPlaneError("identity_unresolved")
                complete = self._reconcile_catalog(
                    session,
                    request=request,
                    payload=payload,
                    now=now,
                )
            except ControlPlaneError:
                raise
            except ValueError as error:
                raise ControlPlaneError("catalog_payload_invalid") from error
            latest_published = session.scalar(
                select(CatalogPublication.published_at)
                .where(
                    CatalogPublication.season == request.season,
                    CatalogPublication.catalog_type == request.catalog_type,
                    CatalogPublication.cutoff == request.cutoff,
                )
                .order_by(CatalogPublication.published_at.desc())
                .limit(1)
            )
            published_at = now
            if latest_published is not None and _aware(latest_published) >= _aware(published_at):
                published_at = _aware(latest_published) + timedelta(microseconds=1)
            publication = CatalogPublication(
                publication_id=_uuid(),
                season=request.season,
                catalog_type=request.catalog_type,
                cutoff=request.cutoff,
                version=version,
                checksum=checksum,
                payload=encoded,
                complete=complete,
                published_at=published_at,
                expires_at=expires_at,
            )
            session.add(publication)
            request.status, request.completed_at, request.catalog_version = "succeeded", now, version
        return publication

    @staticmethod
    def _assert_claims_identity(session: Session, claims: CollectorClaims) -> CollectorIdentity:
        identity = session.get(CollectorIdentity, claims.collector_id)
        if identity is None or not _identity_matches_claims(identity, claims):
            raise ControlPlaneError("invalid_token")
        return identity

    def _claims_allow_catalog(self, claims: CollectorClaims, catalog_type: str) -> bool:
        definition = _surface_definition(f"{catalog_type}_catalog")
        return definition is not None and _claims_allow_surface(
            claims,
            definition=definition,
            provider=definition.provider,
            surface=f"{catalog_type}_catalog",
        )

    @staticmethod
    def _authorized_manifest_scopes(
        session: Session, manifest: CollectionManifest, claims: CollectorClaims
    ) -> set[str]:
        frozen_scopes = set(json.loads(manifest.scopes))
        authorized: set[str] = set()
        for stream in _manifest_streams(session, manifest):
            definition = _stream_definition(stream)
            if _claims_allow_surface(claims, definition=definition, provider=stream.provider):
                authorized.update(frozen_scopes.intersection(_surface_names(definition)))
        return authorized

    def bootstrap_status(
        self, request_id: str, *, claims: CollectorClaims | None = None, now: datetime | None = None
    ) -> BootstrapRequest:
        """Read bounded bootstrap state and expire pending work truthfully."""

        current = _aware(now or self.clock())
        with self.session() as session, session.begin():
            if claims is not None:
                self._assert_claims_identity(session, claims)
            request = session.get(BootstrapRequest, request_id)
            if request is None:
                raise ControlPlaneError("bootstrap_not_found")
            if claims is not None and not self._claims_allow_catalog(claims, request.catalog_type):
                raise ControlPlaneError("scope_denied")
            if request.status == "pending" and _aware(request.expires_at) <= current:
                request.status = "expired"
            return request

    def discover(
        self,
        *,
        claims: CollectorClaims | None = None,
        environment: str | None = None,
        scopes: Iterable[str] = (),
        collector_id: str | None = None,
        owner: str | None = None,
        providers: Iterable[str] = (),
        surfaces: Iterable[str] = (),
        limit: int = 50,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Return bounded pending work visible to one collector deployment.

        Bootstrap requests are deployment-local state, so the service rejects
        a token from a different environment before reading any rows.  A
        generic ``poll`` is only an operation capability; a token can discover
        only manifests whose frozen surfaces match its owner/provider binding.
        Results are ordered newest-first with stable IDs for deterministic
        polling and are never allowed to grow beyond the caller's bound.
        """

        caller_environment = str(environment or (claims.environment if claims else "")).strip()
        if caller_environment != self.environment:
            raise ControlPlaneError("environment_mismatch")
        if claims is not None:
            caller_scopes = set(claims.scopes)
            collector_id, owner = claims.collector_id, claims.owner
            providers, surfaces = claims.providers, claims.surfaces
        else:
            caller_scopes = {str(scope).strip() for scope in scopes if str(scope).strip()}
        if not collector_id or not owner:
            raise ControlPlaneError("surface_scope_required")
        if not caller_scopes.intersection({"poll", "bootstrap", "catalog_publish"}):
            raise ControlPlaneError("scope_denied")
        caller_providers = {str(value).strip() for value in providers if str(value).strip()}
        caller_surfaces = {str(value).strip() for value in surfaces if str(value).strip()}
        if not caller_providers or not caller_surfaces:
            raise ControlPlaneError("surface_scope_required")
        bounded = max(1, min(int(limit), 100))
        current = _aware(now or self.clock())
        effective_claims = claims or CollectorClaims(
            collector_id,
            "",
            caller_environment,
            frozenset(caller_scopes),
            "",
            current,
            owner,
            frozenset(caller_providers),
            frozenset(caller_surfaces),
        )
        visible_requests: list[BootstrapRequest] = []
        visible_manifests: list[dict[str, Any]] = []
        with self.session() as session, session.begin():
            if claims is not None:
                self._assert_claims_identity(session, claims)
            request_stmt = (
                select(BootstrapRequest)
                .where(
                    BootstrapRequest.status == "pending",
                    BootstrapRequest.expires_at > current,
                )
                .order_by(
                    BootstrapRequest.cutoff.desc(),
                    case((BootstrapRequest.catalog_type == "event", 0), else_=1),
                    BootstrapRequest.created_at.desc(),
                    BootstrapRequest.request_id.asc(),
                )
            )
            for request in session.scalars(request_stmt):
                definition = _surface_definition(f"{request.catalog_type}_catalog")
                if definition is not None and _claims_allow_surface(
                    effective_claims,
                    definition=definition,
                    provider=definition.provider,
                    surface=f"{request.catalog_type}_catalog",
                ):
                    visible_requests.append(request)
                    if len(visible_requests) >= bounded:
                        break
            manifest_stmt = (
                select(CollectionManifest)
                .where(
                    CollectionManifest.status == "active",
                    CollectionManifest.collect_before > current,
                )
                .order_by(
                    CollectionManifest.created_at.desc(),
                    CollectionManifest.manifest_id.asc(),
                )
            )
            for manifest in session.scalars(manifest_stmt):
                frozen_scopes = set(json.loads(manifest.scopes))
                selected_streams = _manifest_streams(session, manifest)
                authorized_scopes: set[str] = set()
                for stream in selected_streams:
                    definition = _stream_definition(stream)
                    if _claims_allow_surface(
                        effective_claims,
                        definition=definition,
                        provider=stream.provider,
                    ):
                        authorized_scopes.update(frozen_scopes.intersection(_surface_names(definition)))
                if authorized_scopes:
                    scope_descriptors = _collector_scope_descriptors(
                        authorized_scopes,
                        manifest.cutoff,
                        l15_date_from_by_team=(
                            _manifest_l15_date_from_by_team(self.engine, manifest)
                            if any(
                                scope
                                in {
                                    "shot_types_opponent",
                                    "shot_zones_opponent",
                                    DEFENSIVE_RATING_OBSERVATION,
                                }
                                or scope.endswith("_opponent_l15")
                                or scope == publication_stream(DEFENSIVE_RATING_BASE, "l15")
                                for scope in authorized_scopes
                            )
                            else {}
                        ),
                    )
                    visible_manifests.append(
                        {
                            "manifest_id": manifest.manifest_id,
                            "season": manifest.season,
                            "cutoff": _iso(manifest.cutoff),
                            "collect_before": _iso(manifest.collect_before),
                            "accepted_versions": json.loads(manifest.accepted_versions),
                            "scopes": sorted(authorized_scopes),
                            "scope_descriptors": scope_descriptors,
                            "checksum": manifest.checksum,
                            "status": manifest.status,
                            "repair_group": _collector_repair_group_view(
                                session,
                                manifest,
                                authorized_scopes,
                            ),
                        }
                    )
                    if len(visible_manifests) >= bounded:
                        break
        return {
            "environment": self.environment,
            "bootstrap_requests": [_bootstrap_dict(row) for row in visible_requests],
            "manifests": visible_manifests,
            "obsolete_before_cutoff": max(
                (item["cutoff"] for item in visible_manifests),
                default=None,
            ),
        }

    def create_rehearsal_manifest(
        self, *, claims: CollectorClaims, season: str, cutoff: datetime, now: datetime | None = None
    ) -> CollectionManifest:
        """Issue an isolated validation manifest that can never compose a publication."""

        current = _aware(now or self.clock())
        cutoff = _aware(cutoff)
        if self.environment == "production" or claims.environment != self.environment:
            raise ControlPlaneError("environment_mismatch")
        if not {"poll", "ingest", "catalog_publish"} <= set(claims.scopes):
            raise ControlPlaneError("scope_denied")
        material = {
            "collector": claims.collector_id,
            "season": season,
            "cutoff": _iso(cutoff),
            "scope": "rehearsal_validation",
            "issued_at": _iso(current),
        }
        row = CollectionManifest(
            manifest_id=_uuid(),
            season=str(season),
            cutoff=cutoff,
            collect_before=current + timedelta(minutes=10),
            accepted_versions="[2]",
            scopes='["rehearsal_validation"]',
            checksum=_checksum(_json(material)),
            status="active",
            created_at=current,
        )
        with self.session() as session, session.begin():
            session.add(row)
            _add_audit(
                session,
                actor=claims.collector_id,
                action="collector.rehearsal_manifest",
                resource=row.manifest_id,
                reason="rehearsal_validation",
                details={"season": str(season), "cutoff": _iso(cutoff)},
                created_at=current,
            )
        return row

    def verify_rehearsal_receipt(
        self,
        *,
        claims: CollectorClaims,
        manifest_id: str,
        observation_id: str,
        client_observation_id: str,
        checksum: str,
    ) -> CollectionObservation:
        with self.session() as session:
            row = session.get(CollectionObservation, observation_id)
            manifest = session.get(CollectionManifest, manifest_id)
            if (
                row is None
                or manifest is None
                or row.collector_id != claims.collector_id
                or row.manifest_id != manifest_id
                or row.observation_type != "rehearsal_validation"
                or row.client_observation_id != client_observation_id
                or row.checksum != checksum
                or json.loads(manifest.scopes) != ["rehearsal_validation"]
            ):
                raise ControlPlaneError("rehearsal_receipt_invalid")
            return row

    def rehearsal_operations(
        self, *, claims: CollectorClaims, manifest_id: str, observation_id: str
    ) -> list[str]:
        """Derive proof labels from durable machine, manifest, status, and receipt rows."""

        with self.session() as session:
            manifest_audit = session.scalar(
                select(AuditEvent).where(
                    AuditEvent.actor == claims.collector_id,
                    AuditEvent.action == "collector.rehearsal_manifest",
                    AuditEvent.resource == manifest_id,
                )
            )
            status = session.scalar(
                select(CollectorStatusTransition).where(
                    CollectorStatusTransition.collector_id == claims.collector_id,
                    CollectorStatusTransition.reason.in_({"rehearsal_started", "rehearsal_verified"}),
                )
            )
            observation = session.get(CollectionObservation, observation_id)
        operations: list[str] = []
        if claims.token_id:
            operations.extend(("credential", "auth"))
        if manifest_audit is not None:
            operations.append("discovery")
        if status is not None:
            operations.append("status")
        if observation is not None and observation.manifest_id == manifest_id:
            operations.append("ingestion")
        return operations

    @staticmethod
    def _latest_catalog_in_session(
        session: Session,
        season: str,
        catalog_type: str,
        *,
        cutoff: datetime | None = None,
        now: datetime,
        required_ids: Iterable[str] = (),
    ) -> CatalogPublication | None:
        stmt = select(CatalogPublication).where(
            CatalogPublication.season == season,
            CatalogPublication.catalog_type == catalog_type,
            CatalogPublication.complete.is_(True),
        )
        if cutoff is not None:
            stmt = stmt.where(CatalogPublication.cutoff <= _aware(cutoff))
        rows = list(
            session.scalars(
                stmt.order_by(
                    CatalogPublication.cutoff.desc(),
                    CatalogPublication.published_at.desc(),
                )
            )
        )
        required = {str(value) for value in required_ids}
        for row in rows:
            if row.expires_at is not None and _aware(row.expires_at) <= now:
                continue
            if required:
                try:
                    document = json.loads(row.payload)
                except (TypeError, json.JSONDecodeError):
                    continue
                if not required <= _catalog_identity_ids(document):
                    continue
            return row
        return None

    def latest_catalog(
        self,
        season: str,
        catalog_type: str,
        *,
        cutoff: datetime | None = None,
        now: datetime | None = None,
        required_ids: Iterable[str] = (),
    ) -> CatalogPublication | None:
        current = _aware(now or self.clock())
        with self.session() as session:
            return self._latest_catalog_in_session(
                session,
                season,
                catalog_type,
                cutoff=cutoff,
                now=current,
                required_ids=required_ids,
            )

    def create_manifest(
        self,
        season: str,
        *,
        cutoff: datetime,
        scopes: Iterable[str],
        collect_before: datetime,
        accepted_versions: Iterable[int] = (1, 2),
        required_athlete_ids: Iterable[str] = (),
        repair_group: Mapping[str, Any] | None = None,
    ) -> CollectionManifest:
        now = _aware(self.clock())
        declaration = _normalize_repair_group(repair_group) if repair_group is not None else None
        cutoff, collect_before = _aware(cutoff), _aware(collect_before)
        if cutoff > collect_before or collect_before <= now:
            raise ControlPlaneError("invalid_manifest_window")
        with self.session() as session:
            active = session.get(ActiveSeason, season)
            if active is None or active.status != "active":
                raise ControlPlaneError("season_not_active")
        event = self.latest_catalog(season, "event", cutoff=cutoff, now=now)
        required_ids = _required_athlete_ids(event.payload) if event is not None else set()
        athlete = self.latest_catalog(
            season,
            "athlete",
            cutoff=cutoff,
            now=now,
            required_ids=required_ids,
        )
        # A newer cutoff can never inherit an old Event Catalog.  Athlete
        # identity may reuse the last-good publication for at most seven days,
        # but only after its required identities are derived from the governed
        # Event Catalog.  ``required_athlete_ids`` is retained as a compatibility
        # keyword and deliberately cannot expand or assert completeness.
        if event is None or not event.complete or _aware(event.cutoff) != cutoff:
            raise ControlPlaneError("event_catalog_required")
        if (
            athlete is None
            or not athlete.complete
            or (_aware(now) - _aware(athlete.published_at)).total_seconds() > ATHLETE_REUSE_DAYS * 86400
        ):
            raise ControlPlaneError("athlete_catalog_required")
        try:
            event_document = json.loads(event.payload)
            athlete_document = json.loads(athlete.payload)
            _validate_catalog_payload(
                event_document,
                "event",
                min_event_games=self.min_event_catalog_games,
                min_event_teams=self.min_event_catalog_teams,
                min_athlete_identities=self.min_athlete_catalog_identities,
            )
            _validate_catalog_payload(
                athlete_document,
                "athlete",
                min_event_games=self.min_event_catalog_games,
                min_event_teams=self.min_event_catalog_teams,
                min_athlete_identities=self.min_athlete_catalog_identities,
            )
        except (TypeError, json.JSONDecodeError, ValueError) as error:
            raise ControlPlaneError("catalog_incomplete") from error
        catalog_ids = _catalog_identity_ids(athlete_document)
        if not required_ids <= catalog_ids:
            self.record_identity_unresolved(
                season=season,
                kind="manifest",
                details={
                    "manifest_cutoff": cutoff.isoformat(),
                    "missing_count": len(required_ids - catalog_ids),
                },
            )
            raise ControlPlaneError("identity_unresolved")
        requested_scopes = {str(scope).strip() for scope in scopes if str(scope).strip()}
        scope_list = sorted(
            requested_scopes
            | {
                required
                for definition in SURFACE_REGISTRY
                if definition.stream_key in requested_scopes
                and definition.stream_key in NBA_PUBLICATION_STREAM_KEYS
                and definition.strategy != "never_schedule"
                for required in definition.required
            }
        )
        try:
            versions = sorted({int(version) for version in accepted_versions})
        except (TypeError, ValueError) as error:
            raise ControlPlaneError("invalid_manifest") from error
        registered_scopes = {
            scope
            for definition in SURFACE_REGISTRY
            for scope in (definition.stream_key, definition.scope, *definition.required)
        }
        if (
            not scope_list
            or not versions
            or not set(scope_list) <= registered_scopes
            or len(_json(scope_list).encode()) > MAX_SCOPE_BYTES
        ):
            raise ControlPlaneError("invalid_manifest")
        material = {
            "season": season,
            "cutoff": cutoff.isoformat(),
            "collect_before": collect_before.isoformat(),
            "accepted_versions": versions,
            "scopes": scope_list,
            "event_catalog_publication_id": event.publication_id,
            "event_catalog_checksum": event.checksum,
        }
        if declaration is not None:
            # The group is part of manifest integrity, not a mutable sidecar:
            # the same scopes with and without a repair group are different
            # manifests and must not collide on the checksum uniqueness rule.
            material["repair_group"] = declaration
        digest = _checksum(_json(material))
        with self.session() as session, session.begin():
            from app.services.matchup_authority import (
                lock_matchup_authority_serialization,
            )

            try:
                lock_matchup_authority_serialization(session, season)
            except ValueError as error:
                raise ControlPlaneError("season_not_active") from error
            if not self._catalog_complete_against_governed_evidence(
                session,
                event_document,
                "event",
                season,
            ) or not self._catalog_complete_against_governed_evidence(
                session,
                athlete_document,
                "athlete",
                season,
            ):
                raise ControlPlaneError("catalog_incomplete")
            prior = session.scalars(
                select(CollectionManifest).where(
                    CollectionManifest.season == season, CollectionManifest.status == "active"
                )
            ).all()
            session.query(CollectionManifest).filter(
                CollectionManifest.season == season, CollectionManifest.status == "active"
            ).update({"status": "superseded", "superseded_at": now})
            bound_event = session.get(CatalogPublication, event.publication_id)
            if (
                bound_event is None
                or bound_event.catalog_type != "event"
                or bound_event.season != season
                or _aware(bound_event.cutoff) != cutoff
                or not bound_event.complete
                or bound_event.checksum != event.checksum
                or not publication_payload_matches_checksum(bound_event.payload, bound_event.checksum)
            ):
                raise ControlPlaneError("event_catalog_required")
            row = CollectionManifest(
                manifest_id=_uuid(),
                season=season,
                cutoff=cutoff,
                collect_before=collect_before,
                accepted_versions=_json(versions),
                scopes=_json(scope_list),
                checksum=digest,
                event_catalog_publication_id=bound_event.publication_id,
                event_catalog_checksum=bound_event.checksum,
                status="active",
                created_at=now,
            )
            session.add(row)
            if declaration is not None:
                session.flush()
                _bind_repair_group(
                    session,
                    manifest=row,
                    declaration=declaration,
                    now=now,
                )
            for old in prior:
                old.superseded_by = row.manifest_id
        return row

    def get_manifest(
        self, manifest_id: str, *, claims: CollectorClaims | None = None, now: datetime | None = None
    ) -> CollectionManifest:
        with self.session() as session:
            if claims is not None:
                self._assert_claims_identity(session, claims)
            row = session.get(CollectionManifest, manifest_id)
            if row is None:
                raise ControlPlaneError("manifest_not_found")
            if row.status != "active" or _aware(row.collect_before) <= _aware(now or self.clock()):
                raise ControlPlaneError("manifest_expired")
            if claims is not None:
                authorized_scopes = self._authorized_manifest_scopes(session, row, claims)
                if not authorized_scopes:
                    raise ControlPlaneError("scope_denied")
                row._authorized_scopes = sorted(authorized_scopes)
                row._repair_group = _collector_repair_group_view(
                    session,
                    row,
                    authorized_scopes,
                )
                row._scope_descriptors = _collector_scope_descriptors(
                    authorized_scopes,
                    row.cutoff,
                    l15_date_from_by_team=(
                        _manifest_l15_date_from_by_team(self.engine, row)
                        if any(
                            scope
                            in {
                                "shot_types_opponent",
                                "shot_zones_opponent",
                                DEFENSIVE_RATING_OBSERVATION,
                            }
                            or scope.endswith("_opponent_l15")
                            or scope == publication_stream(DEFENSIVE_RATING_BASE, "l15")
                            for scope in authorized_scopes
                        )
                        else {}
                    ),
                )
            return row

    def repair_group_state(self, manifest_id: str) -> dict[str, Any] | None:
        """Operator view of one manifest's repair group and its guards.

        ``promotable`` reports only that every declared guard still matches
        the live pointer.  Evidence completeness is re-checked by the grouped
        promotion itself; a promotable group is one that has not been
        invalidated by a publication moving after the declaration.
        """

        with self.session() as session:
            if session.get(CollectionManifest, manifest_id) is None:
                raise ControlPlaneError("manifest_not_found")
            found = _repair_group_rows(session, manifest_id)
            if found is None:
                return None
            group, members = found
            promoted = group.promoted_at is not None
            member_states: list[dict[str, Any]] = []
            stale: list[str] = []
            for member in members:
                pointer = session.get(PublicationPointer, member.stream_key)
                active_publication_id = pointer.active_publication_id if pointer is not None else None
                fence = int(pointer.fence) if pointer is not None else 0
                guard_satisfied = active_publication_id == member.expected_publication_id and fence == int(
                    member.expected_fence
                )
                if not guard_satisfied:
                    stale.append(member.stream_key)
                member_states.append(
                    {
                        "stream_key": member.stream_key,
                        "expected_publication_id": member.expected_publication_id,
                        "expected_fence": int(member.expected_fence),
                        "active_publication_id": active_publication_id,
                        "fence": fence,
                        "guard_satisfied": guard_satisfied,
                    }
                )
            return {
                "group_id": group.group_id,
                "manifest_id": group.manifest_id,
                "season": group.season,
                "cutoff": _iso(group.cutoff),
                "reason": group.reason,
                "checksum": group.checksum,
                "members": member_states,
                "stale_members": sorted(stale),
                "promoted_at": _iso(group.promoted_at),
                "promotable": not promoted and not stale,
                "state": (
                    "promoted" if promoted else "guard_stale" if stale else "waiting_for_grouped_execution"
                ),
            }

    def open_cycle(
        self, manifest_id: str, *, completed_game_count: int | None = None, session: Session | None = None
    ) -> CollectionCycle:
        """Open a cycle from the governed Event Catalog.

        ``completed_game_count`` remains a compatibility keyword for older
        callers, but is intentionally ignored.  A caller cannot manufacture a
        no-game or complete-game outcome by submitting an administrator-owned
        count.
        """
        now = self.clock()
        with self._session_scope(session) as session:
            manifest = session.get(CollectionManifest, manifest_id)
            if manifest is None or manifest.status != "active":
                raise ControlPlaneError("manifest_expired")
            active = session.get(ActiveSeason, manifest.season)
            if active is None or active.status != "active":
                raise ControlPlaneError("season_not_active")
            event = (
                session.get(
                    CatalogPublication,
                    manifest.event_catalog_publication_id,
                )
                if manifest.event_catalog_publication_id
                else None
            )
            if (
                event is None
                or not event.complete
                or event.catalog_type != "event"
                or event.season != manifest.season
                or _aware(event.cutoff) != _aware(manifest.cutoff)
                or event.checksum != manifest.event_catalog_checksum
                or (event.expires_at is not None and _aware(event.expires_at) <= _aware(now))
                or not publication_payload_matches_checksum(event.payload, event.checksum)
            ):
                raise ControlPlaneError("event_catalog_required")
            try:
                event_document = json.loads(event.payload)
                _validate_catalog_payload(
                    event_document,
                    "event",
                    min_event_games=self.min_event_catalog_games,
                    min_event_teams=self.min_event_catalog_teams,
                    min_athlete_identities=self.min_athlete_catalog_identities,
                )
            except (TypeError, json.JSONDecodeError, ValueError) as error:
                raise ControlPlaneError("event_catalog_invalid") from error
            if not self._catalog_complete_against_governed_evidence(
                session,
                event_document,
                "event",
                manifest.season,
            ):
                raise ControlPlaneError("event_catalog_incomplete")
            game_count = _completed_game_count(event.payload, cutoff=_aware(manifest.cutoff))
            cycle = CollectionCycle(
                cycle_id=_uuid(),
                season=manifest.season,
                manifest_id=manifest_id,
                cutoff=manifest.cutoff,
                status="no_game" if game_count == 0 else "collecting",
                completed_game_count=game_count,
                created_at=now,
            )
            session.add(cycle)
            try:
                session.flush()
            except IntegrityError as error:
                raise ControlPlaneError("cycle_exists") from error
        return cycle

    def finish_cycle(
        self, cycle_id: str, *, status: str, reason: str | None = None, session: Session | None = None
    ) -> CollectionCycle:
        if status not in {"complete", "attention", "failed"}:
            raise ControlPlaneError("invalid_cycle_status")
        now = self.clock()
        with self._session_scope(session) as session:
            cycle = session.get(CollectionCycle, cycle_id)
            if cycle is None:
                raise ControlPlaneError("cycle_not_found")
            if cycle.status in {"complete", "no_game", "superseded"}:
                raise ControlPlaneError("cycle_immutable")
            if status == "complete":
                manifest = session.get(CollectionManifest, cycle.manifest_id)
                if manifest is None:
                    raise ControlPlaneError("manifest_expired")
                if _cycle_missing_streams(session, self.engine, cycle, manifest):
                    raise ControlPlaneError("cycle_incomplete")
            cycle.status, cycle.completed_at, cycle.attention_reason = status, now, reason
        return cycle

    def govern_not_applicable(
        self, cycle_id: str, stream_key: str, *, actor: str, reason: str, session: Session | None = None
    ) -> GovernedNotApplicable:
        if not actor.strip() or len(reason.strip()) < 3:
            raise ControlPlaneError("reason_required")
        with self._session_scope(session) as session:
            cycle = session.get(CollectionCycle, cycle_id)
            stream = session.get(PublicationStream, stream_key)
            if cycle is None or stream is None:
                raise ControlPlaneError("not_applicable_invalid")
            manifest = session.get(CollectionManifest, cycle.manifest_id)
            if manifest is None or stream not in _manifest_streams(session, manifest):
                raise ControlPlaneError("not_applicable_invalid")
            row = GovernedNotApplicable(
                cycle_id=cycle_id,
                stream_key=stream_key,
                actor=actor[:128],
                reason=reason[:255],
                created_at=self.clock(),
            )
            session.merge(row)
        return row

    def supersede_cycle(
        self, cycle_id: str, *, reason: str, session: Session | None = None
    ) -> CollectionCycle:
        if len(reason.strip()) < 3:
            raise ControlPlaneError("reason_required")
        with self._session_scope(session) as session:
            cycle = session.get(CollectionCycle, cycle_id)
            if cycle is None:
                raise ControlPlaneError("cycle_not_found")
            cycle.status, cycle.superseded_at, cycle.attention_reason = (
                "superseded",
                self.clock(),
                reason.strip()[:64],
            )
        return cycle


class ObservationIngestionService(_SessionService):
    """Validate and durably accept one complete observation envelope."""

    def __init__(
        self,
        engine: Engine,
        *,
        publication_service: PublicationService | None = None,
        collection_control: CollectionControlService | None = None,
        min_event_catalog_games: int = 1,
        min_event_catalog_teams: int = 2,
        min_athlete_catalog_identities: int = 1,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        super().__init__(engine, clock=clock)
        self.publication_service = publication_service
        self.collection_control = collection_control
        self.min_event_catalog_games = max(1, int(min_event_catalog_games))
        self.min_event_catalog_teams = max(2, min(30, int(min_event_catalog_teams)))
        self.min_athlete_catalog_identities = max(1, int(min_athlete_catalog_identities))
        self._identity_locks: dict[str, threading.BoundedSemaphore] = {}
        self._identity_locks_guard = threading.Lock()

    def _acquire_identity_lease(self, claims: CollectorClaims) -> CollectorLeaseGrant:
        """Acquire the cross-worker database lease and return its fence."""

        now = _aware(self.clock())
        owner = secrets.token_urlsafe(18)
        with self.session() as session, session.begin():
            identity = session.get(CollectorIdentity, claims.collector_id)
            if identity is None or not _identity_matches_claims(identity, claims):
                raise ControlPlaneError("invalid_token")
            lease = session.scalar(
                select(CollectorLease)
                .where(CollectorLease.collector_id == claims.collector_id)
                .with_for_update()
            )
            if lease is None:
                try:
                    with session.begin_nested():
                        lease = CollectorLease(
                            collector_id=claims.collector_id,
                            lease_owner=owner,
                            lease_expires_at=now + timedelta(seconds=COLLECTOR_LEASE_SECONDS),
                            fence=1,
                            updated_at=now,
                        )
                        session.add(lease)
                        session.flush()
                except IntegrityError:
                    lease = session.scalar(
                        select(CollectorLease)
                        .where(CollectorLease.collector_id == claims.collector_id)
                        .with_for_update()
                    )
            if lease is None:
                raise ControlPlaneError("collector_busy", retry_after_seconds=COLLECTOR_LEASE_RETRY_SECONDS)
            if (
                lease.lease_owner
                and lease.lease_owner != owner
                and lease.lease_expires_at is not None
                and _aware(lease.lease_expires_at) > now
            ):
                retry_after = max(
                    COLLECTOR_LEASE_RETRY_SECONDS,
                    int(math.ceil((_aware(lease.lease_expires_at) - now).total_seconds())),
                )
                raise ControlPlaneError("collector_busy", retry_after_seconds=retry_after)
            lease.lease_owner = owner
            lease.lease_expires_at = now + timedelta(seconds=COLLECTOR_LEASE_SECONDS)
            lease.fence = int(lease.fence or 0) + 1
            lease.updated_at = now
            session.flush()
        return CollectorLeaseGrant(owner=owner, fence=int(lease.fence))

    def _release_identity_lease(self, claims: CollectorClaims, grant: CollectorLeaseGrant | str) -> None:
        owner = grant.owner if isinstance(grant, CollectorLeaseGrant) else grant
        fence = grant.fence if isinstance(grant, CollectorLeaseGrant) else None
        now = _aware(self.clock())
        with self.session() as session, session.begin():
            lease = session.scalar(
                select(CollectorLease)
                .where(CollectorLease.collector_id == claims.collector_id)
                .with_for_update()
            )
            if (
                lease is not None
                and lease.lease_owner == owner
                and (fence is None or int(lease.fence or 0) == fence)
            ):
                lease.lease_owner = None
                lease.lease_expires_at = now
                lease.updated_at = now

    def _assert_identity_lease(
        self, session: Session, claims: CollectorClaims, grant: CollectorLeaseGrant
    ) -> None:
        """Fence accepted work immediately before its enclosing commit.

        The row lock is held until the observation/job transaction commits. A
        worker whose lease expired and was taken over therefore cannot commit
        an observation or enqueue a composition job under its stale fence.
        Extending the still-valid lease while holding the row lock also gives
        a waiting worker a truthful retry decision after this transaction.
        """

        now = _aware(self.clock())
        lease = session.scalar(
            select(CollectorLease).where(CollectorLease.collector_id == claims.collector_id).with_for_update()
        )
        if (
            lease is None
            or lease.lease_owner != grant.owner
            or int(lease.fence or 0) != int(grant.fence)
            or lease.lease_expires_at is None
            or _aware(lease.lease_expires_at) <= now
        ):
            raise ControlPlaneError("stale_lease")
        lease.lease_expires_at = now + timedelta(seconds=COLLECTOR_LEASE_SECONDS)
        lease.updated_at = now
        session.flush()

    def _preflight_payload(
        self,
        envelope: Mapping[str, Any],
        payload: bytes | str,
        *,
        compressed: bool,
        max_payload_bytes: int,
        max_compressed_bytes: int,
    ) -> None:
        """Reject oversized/malformed input before taking a database lease."""

        if compressed and isinstance(payload, str):
            payload = payload.encode()
        if not isinstance(payload, (bytes, bytearray)):
            raise ControlPlaneError("malformed_payload")
        raw = bytes(payload)
        if len(raw) > (max_compressed_bytes if compressed else max_payload_bytes):
            raise ControlPlaneError("payload_too_large")
        decoded = (
            decompress_gzip_limited(
                raw,
                max_output_bytes=max_payload_bytes,
                max_input_bytes=max_compressed_bytes,
            )
            if compressed
            else raw
        )
        try:
            value = json.loads(decoded, parse_constant=lambda name: (_ for _ in ()).throw(ValueError(name)))
            _validate_observation_payload(
                value,
                observation_type=str(envelope.get("observation_type", "")),
                min_event_catalog_games=self.min_event_catalog_games,
                min_event_catalog_teams=self.min_event_catalog_teams,
                min_athlete_catalog_identities=self.min_athlete_catalog_identities,
            )
            _validate_observation_scope_identity(
                value,
                observation_type=str(envelope.get("observation_type", "")),
                scope=envelope.get("scope"),
            )
        except UnresolvedIdentityError as error:
            if self.collection_control is not None and envelope.get("season"):
                self.collection_control.record_identity_unresolved(
                    season=str(envelope["season"]),
                    kind=str(envelope.get("observation_type", "observation")),
                    details={
                        "provider": str(envelope.get("provider", "")),
                        "client_observation_id": str(envelope.get("client_observation_id", "")),
                    },
                )
            raise ControlPlaneError("identity_unresolved") from error
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as error:
            raise ControlPlaneError("malformed_payload") from error

    def ingest(
        self,
        claims: CollectorClaims,
        envelope: Mapping[str, Any],
        payload: bytes | str,
        *,
        compressed: bool = False,
        max_payload_bytes: int = MAX_ENVELOPE_BYTES,
        max_compressed_bytes: int = MAX_COMPRESSED_BYTES,
    ) -> ObservationReceipt:
        """Accept an envelope under the database-backed identity lease.

        The semaphore only reduces local contention.  The lease row is the
        authority across Railway workers and expires for crash recovery.
        """
        with self._identity_locks_guard:
            lock = self._identity_locks.setdefault(claims.collector_id, threading.BoundedSemaphore(1))
        if not lock.acquire(blocking=False):
            raise ControlPlaneError("collector_busy", retry_after_seconds=COLLECTOR_LEASE_RETRY_SECONDS)
        lease_grant = None
        try:
            self._preflight_payload(
                envelope,
                payload,
                compressed=compressed,
                max_payload_bytes=max_payload_bytes,
                max_compressed_bytes=max_compressed_bytes,
            )
            lease_grant = self._acquire_identity_lease(claims)
            return self._ingest(
                claims,
                envelope,
                payload,
                compressed=compressed,
                max_payload_bytes=max_payload_bytes,
                max_compressed_bytes=max_compressed_bytes,
                lease_grant=lease_grant,
            )
        finally:
            if lease_grant is not None:
                self._release_identity_lease(claims, lease_grant)
            lock.release()

    def ingest_catalog(
        self,
        claims: CollectorClaims,
        envelope: Mapping[str, Any],
        payload: bytes | str,
        *,
        request_id: str,
        catalog_version: str,
        expires_at: datetime | None = None,
        max_payload_bytes: int = MAX_ENVELOPE_BYTES,
        max_compressed_bytes: int = MAX_COMPRESSED_BYTES,
    ) -> CatalogPublication:
        """Accept and publish one catalog through the normal envelope gate."""

        with self._identity_locks_guard:
            lock = self._identity_locks.setdefault(claims.collector_id, threading.BoundedSemaphore(1))
        if not lock.acquire(blocking=False):
            raise ControlPlaneError("collector_busy", retry_after_seconds=COLLECTOR_LEASE_RETRY_SECONDS)
        lease_grant = None
        try:
            self._preflight_payload(
                envelope,
                payload,
                compressed=False,
                max_payload_bytes=max_payload_bytes,
                max_compressed_bytes=max_compressed_bytes,
            )
            lease_grant = self._acquire_identity_lease(claims)
            return self._ingest(
                claims,
                envelope,
                payload,
                compressed=False,
                max_payload_bytes=max_payload_bytes,
                max_compressed_bytes=max_compressed_bytes,
                catalog_request_id=request_id,
                catalog_version=catalog_version,
                catalog_expires_at=expires_at,
                lease_grant=lease_grant,
            )
        finally:
            if lease_grant is not None:
                self._release_identity_lease(claims, lease_grant)
            lock.release()

    def _ingest(
        self,
        claims: CollectorClaims,
        envelope: Mapping[str, Any],
        payload: bytes | str,
        *,
        compressed: bool = False,
        max_payload_bytes: int = MAX_ENVELOPE_BYTES,
        max_compressed_bytes: int = MAX_COMPRESSED_BYTES,
        catalog_request_id: str | None = None,
        catalog_version: str | None = None,
        catalog_expires_at: datetime | None = None,
        lease_grant: CollectorLeaseGrant | None = None,
    ) -> ObservationReceipt | CatalogPublication:
        if not isinstance(envelope, Mapping):
            raise ControlPlaneError("malformed_envelope")
        if compressed and isinstance(payload, str):
            payload = payload.encode()
        if not isinstance(payload, (bytes, bytearray)):
            raise ControlPlaneError("malformed_payload")
        raw = bytes(payload)
        if len(raw) > max_compressed_bytes if compressed else len(raw) > max_payload_bytes:
            raise ControlPlaneError("payload_too_large")
        decoded = (
            decompress_gzip_limited(
                raw,
                max_output_bytes=max_payload_bytes,
                max_input_bytes=max_compressed_bytes,
            )
            if compressed
            else raw
        )
        try:
            value = json.loads(decoded, parse_constant=lambda name: (_ for _ in ()).throw(ValueError(name)))
            _validate_observation_payload(
                value,
                observation_type=str(envelope.get("observation_type", "")),
                min_event_catalog_games=self.min_event_catalog_games,
                min_event_catalog_teams=self.min_event_catalog_teams,
                min_athlete_catalog_identities=self.min_athlete_catalog_identities,
            )
        except UnresolvedIdentityError as error:
            if self.collection_control is not None and envelope.get("season"):
                self.collection_control.record_identity_unresolved(
                    season=str(envelope["season"]),
                    kind=str(envelope.get("observation_type", "observation")),
                    details={
                        "provider": str(envelope.get("provider", "")),
                        "client_observation_id": str(envelope.get("client_observation_id", "")),
                    },
                )
            raise ControlPlaneError("identity_unresolved") from error
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as error:
            raise ControlPlaneError("malformed_payload") from error
        if not isinstance(value, (dict, list)):
            raise ControlPlaneError("malformed_payload")
        canonical_payload = _json(value).encode()
        required = {
            "manifest_id",
            "client_observation_id",
            "environment",
            "provider",
            "observation_type",
            "scope",
            "season",
            "cutoff",
            "schema_version",
            "retrieved_at",
            "checksum",
        }
        if set(envelope) != required:
            raise ControlPlaneError("malformed_envelope")
        if catalog_request_id is None and "ingest" not in claims.scopes:
            raise ControlPlaneError("scope_denied")
        if catalog_request_id is not None and not claims.scopes.intersection(
            {"catalog_publish", "bootstrap", "ingest"}
        ):
            raise ControlPlaneError("scope_denied")
        if envelope["environment"] != claims.environment or envelope["season"] is None:
            raise ControlPlaneError("environment_mismatch")
        raw_schema_version = envelope["schema_version"]
        if isinstance(raw_schema_version, bool) or not isinstance(raw_schema_version, int):
            raise ControlPlaneError("schema_unsupported")
        schema_version = raw_schema_version
        if not isinstance(envelope["provider"], str) or not envelope["provider"].strip():
            raise ControlPlaneError("provider_not_registered")
        if not isinstance(envelope["observation_type"], str):
            raise ControlPlaneError("invalid_observation_type")
        observation_type = envelope["observation_type"].strip()
        if not observation_type:
            raise ControlPlaneError("invalid_observation_type")
        if not isinstance(envelope["client_observation_id"], str):
            raise ControlPlaneError("invalid_observation_id")
        client_id = envelope["client_observation_id"].strip()
        if not client_id or len(client_id) > 128:
            raise ControlPlaneError("invalid_observation_id")
        scope_text = _json(envelope["scope"])
        if len(scope_text.encode()) > MAX_SCOPE_BYTES:
            raise ControlPlaneError("scope_limit")
        raw_manifest_id = envelope["manifest_id"]
        if catalog_request_id is None:
            if not isinstance(raw_manifest_id, str) or not raw_manifest_id.strip():
                raise ControlPlaneError("manifest_not_found")
            manifest_id = raw_manifest_id.strip()
        else:
            if raw_manifest_id is not None:
                raise ControlPlaneError("manifest_scope_mismatch")
            manifest_id = ""
        checksum = str(envelope.get("checksum") or "")
        if not checksum or checksum != _checksum(decoded):
            raise ControlPlaneError("checksum_mismatch")
        now = self.clock()
        with self.session() as session, session.begin():
            scope_value = envelope["scope"]
            catalog_request = None
            if catalog_request_id is not None:
                if self.collection_control is None:
                    raise ControlPlaneError("control_plane_unavailable")
                if observation_type not in {"event_catalog", "athlete_catalog"}:
                    raise ControlPlaneError("catalog_observation_invalid")
                if envelope.get("manifest_id") is not None:
                    raise ControlPlaneError("manifest_scope_mismatch")
                catalog_request = session.get(BootstrapRequest, catalog_request_id)
                if catalog_request is None:
                    raise ControlPlaneError("bootstrap_not_found")
                if catalog_request.status != "pending" or _aware(catalog_request.expires_at) <= _aware(now):
                    if catalog_request.status == "succeeded":
                        existing = session.scalar(
                            select(CollectionObservation).where(
                                CollectionObservation.collector_id == claims.collector_id,
                                CollectionObservation.client_observation_id == client_id,
                            )
                        )
                        if existing is not None and existing.checksum == checksum:
                            publication = session.scalar(
                                select(CatalogPublication)
                                .where(
                                    CatalogPublication.season == catalog_request.season,
                                    CatalogPublication.catalog_type == catalog_request.catalog_type,
                                    CatalogPublication.cutoff == catalog_request.cutoff,
                                )
                                .order_by(CatalogPublication.published_at.desc())
                            )
                            if publication is not None:
                                return publication
                    raise ControlPlaneError("bootstrap_expired")
                expected_type = f"{catalog_request.catalog_type}_catalog"
                if observation_type != expected_type:
                    raise ControlPlaneError("catalog_observation_invalid")
                catalog_definition = _surface_definition(observation_type)
                if catalog_definition is None or not _claims_allow_surface(
                    claims,
                    definition=catalog_definition,
                    provider=str(envelope["provider"]).strip(),
                    surface=observation_type,
                ):
                    raise ControlPlaneError("scope_denied")
                if catalog_request.season != str(envelope["season"]):
                    raise ControlPlaneError("manifest_scope_mismatch")
                if _aware(catalog_request.cutoff) != _aware(_parse_datetime(envelope["cutoff"])):
                    raise ControlPlaneError("manifest_scope_mismatch")
                if catalog_version is None or not catalog_version.strip():
                    raise ControlPlaneError("invalid_catalog_version")
                if isinstance(scope_value, Mapping):
                    window = scope_value.get("window", scope_value.get("scope"))
                    if window not in {"regular_season", "season", "whole_season"}:
                        raise ControlPlaneError("scope_unsupported")
                elif str(scope_value) not in {"regular_season", "season", "whole_season"}:
                    raise ControlPlaneError("scope_unsupported")
            else:
                manifest = session.get(CollectionManifest, manifest_id)
                if manifest is None or manifest.status != "active":
                    raise ControlPlaneError("manifest_expired")
                if _aware(now) >= _aware(manifest.collect_before):
                    raise ControlPlaneError("manifest_expired")
                if schema_version not in set(json.loads(manifest.accepted_versions)):
                    raise ControlPlaneError("schema_unsupported")
                if manifest.season != str(envelope["season"]) or _aware(manifest.cutoff) != _aware(
                    _parse_datetime(envelope["cutoff"])
                ):
                    raise ControlPlaneError("manifest_scope_mismatch")
                _validate_opponent_window_scope(
                    scope_value,
                    observation_type=observation_type,
                    season=str(envelope["season"]),
                    cutoff=_aware(manifest.cutoff),
                    l15_date_from_by_team=(
                        _manifest_l15_date_from_by_team(self.engine, manifest)
                        if observation_type
                        in {
                            "shot_types_opponent",
                            "shot_zones_opponent",
                        }
                        and isinstance(scope_value, Mapping)
                        and str(scope_value.get("window", "")).casefold() == "l15"
                        else {}
                    ),
                )
                _validate_team_rating_window_scope(
                    scope_value,
                    observation_type=observation_type,
                    season=str(envelope["season"]),
                    cutoff=_aware(manifest.cutoff),
                )
                allowed_scopes = set(json.loads(manifest.scopes))
                if observation_type not in allowed_scopes and "*" not in allowed_scopes:
                    raise ControlPlaneError("scope_denied")
                rehearsal_validation = observation_type == "rehearsal_validation" and allowed_scopes == {
                    "rehearsal_validation"
                }
            if self.publication_service is not None and catalog_request is None and not rehearsal_validation:
                window = (
                    scope_value.get("window", scope_value.get("scope"))
                    if isinstance(scope_value, Mapping)
                    else None
                )
                stream = self._registered_stream(
                    session,
                    observation_type,
                    envelope["provider"].strip(),
                    window=str(window) if window is not None else None,
                )
                if stream is None:
                    raise ControlPlaneError("provider_not_registered")
                if not _claims_allow_surface(
                    claims,
                    definition=_stream_definition(stream),
                    provider=envelope["provider"].strip(),
                    surface=observation_type,
                ):
                    raise ControlPlaneError("scope_denied")
                if schema_version not in set(json.loads(stream.schema_versions)):
                    raise ControlPlaneError("schema_unsupported")
                supported_windows = set(json.loads(stream.supported_windows))
                if isinstance(scope_value, Mapping) and supported_windows and window is None:
                    raise ControlPlaneError("scope_unsupported")
                if window is not None and str(window) not in supported_windows:
                    raise ControlPlaneError("scope_unsupported")
            elif catalog_request is None and not rehearsal_validation:
                definition = _surface_definition(observation_type)
                if definition is None or not _claims_allow_surface(
                    claims,
                    definition=definition,
                    provider=envelope["provider"].strip(),
                    surface=observation_type,
                ):
                    raise ControlPlaneError("scope_denied")
            if not isinstance(scope_value, (str, Mapping, list, tuple)):
                raise ControlPlaneError("invalid_scope")
            existing = session.scalar(
                select(CollectionObservation).where(
                    CollectionObservation.collector_id == claims.collector_id,
                    CollectionObservation.client_observation_id == client_id,
                )
            )
            if existing is not None:
                if existing.checksum != checksum:
                    # The rejection itself is append-only evidence.  It is
                    # intentionally written through a short independent
                    # transaction because the enclosing ingestion transaction
                    # must roll back and cannot erase the audit record.
                    with self.session() as audit_session, audit_session.begin():
                        _add_audit(
                            audit_session,
                            actor=claims.collector_id,
                            action="observation.rejected",
                            resource=client_id,
                            reason="observation_id_checksum_conflict",
                            details={
                                "collector_id": claims.collector_id,
                                "existing_checksum": existing.checksum[:12],
                                "received_checksum": checksum[:12],
                            },
                            created_at=now,
                        )
                    raise ControlPlaneError("observation_id_conflict")
                if catalog_request is not None:
                    publication = session.scalar(
                        select(CatalogPublication)
                        .where(
                            CatalogPublication.season == catalog_request.season,
                            CatalogPublication.catalog_type == catalog_request.catalog_type,
                            CatalogPublication.cutoff == catalog_request.cutoff,
                        )
                        .order_by(CatalogPublication.published_at.desc())
                    )
                    if publication is None:
                        raise ControlPlaneError("catalog_publication_missing")
                    return publication
                return ObservationReceipt(existing.observation_id, client_id, checksum, replay=True)
            row = CollectionObservation(
                observation_id=_uuid(),
                client_observation_id=client_id,
                collector_id=claims.collector_id,
                environment=claims.environment,
                provider=envelope["provider"].strip(),
                observation_type=observation_type,
                manifest_id=None if catalog_request is not None else manifest_id,
                scope=scope_text,
                season=str(envelope["season"]),
                cutoff=_parse_datetime(envelope["cutoff"]),
                schema_version=schema_version,
                checksum=checksum,
                payload=canonical_payload.decode(),
                payload_bytes=len(canonical_payload),
                retrieved_at=_parse_datetime(envelope["retrieved_at"]),
                accepted_at=now,
            )
            session.add(row)
            try:
                session.flush()
            except IntegrityError as error:
                session.rollback()
                raise ControlPlaneError("observation_race") from error
            if catalog_request is not None:
                publication = self.collection_control.publish_catalog(
                    catalog_request_id,
                    value,
                    version=catalog_version or "",
                    checksum=checksum,
                    expires_at=catalog_expires_at,
                    session=session,
                )
            elif self.publication_service is not None and not rehearsal_validation:
                self.publication_service.enqueue_for_observation(
                    observation_type,
                    season=str(envelope["season"]),
                    cutoff=_parse_datetime(envelope["cutoff"]),
                    manifest_id=manifest_id,
                    window=str(window) if window is not None else None,
                    session=session,
                )
            if lease_grant is not None:
                self._assert_identity_lease(session, claims, lease_grant)
            if catalog_request is not None:
                return publication
        return ObservationReceipt(row.observation_id, client_id, checksum)

    @staticmethod
    def _registered_stream(
        session: Session,
        observation_type: str,
        provider: str,
        *,
        window: str | None = None,
    ) -> PublicationStream | None:
        """Resolve ownership from the executable registry persisted at boot."""
        streams = session.scalars(select(PublicationStream).where(PublicationStream.enabled.is_(True))).all()
        for stream in streams:
            supported_windows = set(json.loads(stream.supported_windows))
            if (
                stream.provider == provider
                and observation_type in set(json.loads(stream.required_observations))
                and (window is None or not supported_windows or window in supported_windows)
            ):
                return stream
        return None


PRUNE_KEEP_REASONS: Final[tuple[str, ...]] = (
    "active",
    "previous",
    "candidate",
    "season_latest",
    "cutover_restore",
    "as_of",
)


@dataclass(frozen=True, slots=True)
class PruneResult:
    """What one ``prune_history`` run deleted and kept, by reason.

    A kept version is counted under the first matching reason, in the order of
    ``PRUNE_KEEP_REASONS``.
    """

    deleted: int
    kept: Mapping[str, int]


class PublicationService(_SessionService):
    """Register streams and atomically advance or roll back publications."""

    def __init__(
        self, engine: Engine, *, clock: Callable[[], datetime] = utcnow, l15_expectation_resolver=None
    ) -> None:
        super().__init__(engine, clock=clock)
        self.l15_expectation_resolver = l15_expectation_resolver

    def governed_publication_write_capability(self):
        """Issue the capability used by the governed matchup writer."""

        from app.services.team_matchup_repository import (
            create_publication_write_capability,
        )

        return create_publication_write_capability(self.engine)

    def stream_enabled(self, stream_key: str, *, session: Session | None = None) -> bool:
        with self._session_scope(session) as session:
            stream = session.get(PublicationStream, stream_key)
            if stream is None:
                raise ControlPlaneError("stream_not_found")
            return bool(stream.enabled)

    def register_stream(
        self,
        stream_key: str,
        *,
        provider: str,
        owner: str,
        required_observations: Iterable[str],
        publication_strategy: str,
        supported_windows: Iterable[str] = (),
        enabled: bool | None = None,
        schema_versions: Iterable[int] = (1, 2),
        completeness_rule: str = "base_complete",
        freshness_rule: str = "cutoff_current",
    ) -> PublicationStream:
        if not stream_key or not provider or not owner:
            raise ControlPlaneError("invalid_stream")
        definition = next((item for item in SURFACE_REGISTRY if item.stream_key == stream_key), None)
        if definition is not None and definition.strategy == "never_schedule" and enabled:
            raise ControlPlaneError("stream_unavailable")
        now = self.clock()
        with self.session() as session, session.begin():
            # Writers lock this same stream row inside their transaction
            # before checking the fence.  Taking it here makes activation and
            # the final legacy write decision serialize on one generation.
            row = session.scalar(
                select(PublicationStream).where(PublicationStream.stream_key == stream_key).with_for_update()
            )
            if row is None:
                row = PublicationStream(
                    stream_key=stream_key,
                    provider=provider,
                    owner=owner,
                    required_observations=_json(sorted(set(required_observations))),
                    publication_strategy=publication_strategy,
                    supported_windows=_json(sorted(set(supported_windows))),
                    schema_versions=_json(sorted(set(schema_versions))),
                    completeness_rule=completeness_rule,
                    freshness_rule=freshness_rule,
                    enabled=bool(enabled),
                    created_at=now,
                )
                session.add(row)
            else:
                row.provider, row.owner = provider, owner
                row.required_observations = _json(sorted(set(required_observations)))
                row.publication_strategy = publication_strategy
                row.supported_windows = _json(sorted(set(supported_windows)))
                row.schema_versions = _json(sorted(set(schema_versions)))
                row.completeness_rule, row.freshness_rule = completeness_rule, freshness_rule
                if enabled is not None:
                    row.enabled = enabled
        return row

    def register_default_streams(self) -> tuple[PublicationStream, ...]:
        now = self.clock()
        with self.session() as session, session.begin():
            rows = []
            _lock_streams(session, (item["stream_key"] for item in SURFACE_REGISTRY))
            for definition in SURFACE_REGISTRY:
                row = session.scalar(
                    select(PublicationStream)
                    .where(PublicationStream.stream_key == definition["stream_key"])
                    .with_for_update()
                )
                if row is None:
                    row = PublicationStream(
                        stream_key=definition["stream_key"],
                        provider=definition["provider"],
                        owner=definition["owner"],
                        required_observations=_json(sorted(set(definition["required"]))),
                        publication_strategy=definition["strategy"],
                        supported_windows=_json(sorted(set(definition["windows"]))),
                        schema_versions=_json(sorted(set(definition["schema"]))),
                        completeness_rule=definition["complete"],
                        freshness_rule=definition["freshness"],
                        enabled=False,
                        created_at=now,
                    )
                    session.add(row)
                else:
                    row.provider = definition["provider"]
                    row.owner = definition["owner"]
                    row.required_observations = _json(sorted(set(definition["required"])))
                    row.publication_strategy = definition["strategy"]
                    row.supported_windows = _json(sorted(set(definition["windows"])))
                    row.schema_versions = _json(sorted(set(definition["schema"])))
                    row.completeness_rule = definition["complete"]
                    row.freshness_rule = definition["freshness"]
                rows.append(row)
            session.flush()
            return tuple(rows)

    @staticmethod
    def _assert_rebound_identity(
        session: Session,
        candidate: PublicationVersion,
        *,
        window: str,
        expected_traditional_publication_id: str | None,
    ) -> None:
        """Hold the Rebound Types candidate to the identity evidence.

        The same validator the evidence script runs: each team's six slices add
        up to the player-credited ``OPP_REB`` of the ACTIVE traditional
        publication for the same games, over the same 30 teams.  The traditional
        pointer is locked for the rest of this transaction, so it cannot move
        between this check and the candidate's own pointer binding; when the
        operator names the traditional publication the evidence was cut against,
        a pointer that has moved since refuses the activation.
        """

        traditional_pointer = session.scalar(
            select(PublicationPointer)
            .where(PublicationPointer.stream_key == f"traditional_opponent_{window}")
            .with_for_update()
        )
        active = (
            session.get(PublicationVersion, traditional_pointer.active_publication_id)
            if traditional_pointer is not None and traditional_pointer.active_publication_id
            else None
        )
        if active is None or active.season != candidate.season:
            raise ControlPlaneError("rebound_identity_evidence_unavailable")
        if (
            expected_traditional_publication_id is not None
            and active.publication_id != expected_traditional_publication_id
        ):
            raise ControlPlaneError("traditional_pointer_moved")
        try:
            failures = rebound_identity_failures(
                json.loads(candidate.payload),
                json.loads(active.payload),
                window=window,
            )
        except (TypeError, ValueError):
            failures = [{"failure": "payload_malformed"}]
        if failures:
            raise ControlPlaneError("rebound_identity_failed")

    def activate_stream(
        self,
        stream_key: str,
        *,
        reason: str,
        season: str | None = None,
        cutoff: datetime | None = None,
        expected_l15_game_ids=None,
        expected_game_ids_by_team=None,
        parity_artifact_id: str | None = None,
        candidate_publication_id: str | None = None,
        actor: str = "operator",
        require_candidate: bool = False,
        expected_traditional_publication_id: str | None = None,
        session: Session | None = None,
    ) -> PublicationStream:
        if len(reason.strip()) < 3:
            raise ControlPlaneError("reason_required")
        with self._session_scope(session) as session:
            # Writers take this same row lock before touching the legacy
            # tables.  Activation must serialize on it before validating and
            # enabling the candidate; a plain identity read leaves a race in
            # which an old writer can commit after the cutover decision.
            row = session.scalar(
                select(PublicationStream).where(PublicationStream.stream_key == stream_key).with_for_update()
            )
            if row is None:
                raise ControlPlaneError("stream_not_found")
            if stream_key in {"traditional_opponent", "assist_locations"}:
                raise ControlPlaneError("stream_unavailable")
            if any(stream_key in family for family in COUPLED_PUBLICATION_STREAM_FAMILIES):
                # Activation moves one pointer.  Once a coupled family is
                # bound, that would leave the product observing two
                # generations of one fact, so the family promotion path owns
                # every later move.  Initial binding is still allowed: it is
                # the ledger cutover, and there is no sibling generation to
                # disagree with yet.
                bound = session.scalar(
                    select(PublicationPointer).where(PublicationPointer.stream_key == stream_key)
                )
                if bound is not None and bound.active_publication_id:
                    raise ControlPlaneError("publication_family_coupled")
            definition = next((item for item in SURFACE_REGISTRY if item.stream_key == stream_key), None)
            if definition is not None and definition.strategy == "never_schedule":
                raise ControlPlaneError("stream_unavailable")
            parity_stream = (
                stream_key
                if stream_key
                in {
                    "player_game_logs",
                    "traditional_opponent",
                    "traditional_opponent_season",
                    "traditional_opponent_l15",
                    "assist_locations_season",
                    "assist_locations_l15",
                    "player_per36",
                }
                else None
            )
            if require_candidate and not candidate_publication_id:
                raise ControlPlaneError("publication_candidate_required")
            expected_game_ids_by_team = (
                None
                if _requires_team_window_expectation(stream_key)
                else expected_game_ids_by_team or expected_l15_game_ids
            )
            candidate = None
            if candidate_publication_id is not None:
                # A parity artifact may be the evidence for a candidate that
                # was already made active by an earlier attempt.  Keep that
                # evidence check meaningful, while ordinary activations stay
                # strict and accept candidates only once, before activation.
                candidate_statuses = ("candidate", "active") if parity_stream is not None else ("candidate",)
                candidate = session.scalar(
                    select(PublicationVersion)
                    .where(
                        PublicationVersion.publication_id == candidate_publication_id,
                        PublicationVersion.stream_key == stream_key,
                        PublicationVersion.status.in_(candidate_statuses),
                    )
                    .order_by(PublicationVersion.version.desc())
                    .limit(1)
                )
                if candidate is None:
                    raise ControlPlaneError("publication_candidate_invalid")
                if not publication_payload_matches_checksum(
                    candidate.payload,
                    candidate.checksum,
                ):
                    raise ControlPlaneError("publication_checksum_mismatch")
                if season is not None and candidate.season != season:
                    raise ControlPlaneError("publication_candidate_invalid")
                if cutoff is not None and (
                    cutoff.tzinfo is None or _aware(candidate.cutoff) != _aware(cutoff)
                ):
                    raise ControlPlaneError("publication_candidate_invalid")
                if _requires_team_window_expectation(stream_key):
                    try:
                        authority = verify_publication_authority(session, candidate)
                        if self.l15_expectation_resolver is None:
                            raise PublicationGovernanceUnavailable()
                        expected_game_ids_by_team = resolve_governed_team_game_ids(
                            self.l15_expectation_resolver,
                            candidate.season,
                            _aware(candidate.cutoff),
                            window=("l15" if stream_key.endswith("_l15") else "season"),
                            manifest_id=authority.manifest_id,
                            event_catalog_publication_id=(authority.event_catalog_publication_id),
                            event_catalog_checksum=(authority.event_catalog_checksum),
                        )
                    except PublicationGovernanceUnavailable as error:
                        raise ControlPlaneError("publication_governance_unavailable") from error
            if parity_stream is not None:
                if (
                    season is None
                    or cutoff is None
                    or parity_artifact_id is None
                    or candidate_publication_id is None
                ):
                    raise ControlPlaneError("ledger_parity_evidence_required")
                if (
                    not _valid_season(season)
                    or cutoff.tzinfo is None
                    or not parity_artifact_id.strip()
                    or not candidate_publication_id.strip()
                ):
                    raise ControlPlaneError("ledger_parity_evidence_required")
                if (
                    candidate is None
                    or candidate.season != season
                    or _aware(candidate.cutoff) != _aware(cutoff)
                ):
                    raise ControlPlaneError("publication_candidate_invalid")
                artifact = session.scalar(
                    select(LedgerParityArtifact)
                    .where(
                        LedgerParityArtifact.artifact_id == parity_artifact_id,
                        LedgerParityArtifact.stream_key == parity_stream,
                        LedgerParityArtifact.season == season,
                        LedgerParityArtifact.cutoff == _aware(cutoff),
                        LedgerParityArtifact.publication_id == candidate_publication_id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if (
                    candidate is None
                    or artifact is None
                    or artifact.payload_checksum != candidate.checksum
                    or artifact.decision == "rejected"
                    or (artifact.status != "exact" and artifact.decision != "approved")
                ):
                    raise ControlPlaneError("ledger_parity_pending")
                if parity_stream in {
                    "traditional_opponent_season",
                    "traditional_opponent_l15",
                    "assist_locations_season",
                    "assist_locations_l15",
                    "player_per36",
                }:
                    from app.services.ledger_parity import (
                        matchup_parity_artifact_is_activatable,
                        matchup_parity_cohort_is_activatable,
                    )

                    if not matchup_parity_artifact_is_activatable(
                        artifact, stream_key=parity_stream, session=session
                    ):
                        raise ControlPlaneError("ledger_parity_hard_failure")
                    if not matchup_parity_cohort_is_activatable(
                        session,
                        season=season,
                        cutoff=cutoff,
                        candidate_publication_id=candidate_publication_id,
                        artifact_id=parity_artifact_id,
                    ):
                        raise ControlPlaneError("ledger_parity_cohort_incomplete")
            if candidate is not None and row.provider == "ledger":
                self._assert_candidate_ledger_lineage(session, candidate)
            if candidate is not None:
                _validate_activation_candidate_payload(
                    stream_key,
                    candidate.payload,
                    season=candidate.season,
                    expected_game_ids_by_team=expected_game_ids_by_team,
                )
            if candidate is not None and stream_key in _REBOUND_TEAM_STREAM_WINDOWS:
                self._assert_rebound_identity(
                    session,
                    candidate,
                    window=_REBOUND_TEAM_STREAM_WINDOWS[stream_key],
                    expected_traditional_publication_id=(expected_traditional_publication_id),
                )
            pointer = session.scalar(
                select(PublicationPointer)
                .where(PublicationPointer.stream_key == stream_key)
                .with_for_update()
            )
            publication_id = candidate_publication_id
            if candidate is not None:
                duplicate = session.scalar(
                    select(PublicationActivation.activation_id)
                    .where(
                        PublicationActivation.stream_key == stream_key,
                        PublicationActivation.publication_id == candidate.publication_id,
                    )
                    .limit(1)
                )
                if duplicate is not None:
                    raise ControlPlaneError("activation_already_recorded")
                now = self.clock()
                if pointer is None:
                    pointer = PublicationPointer(
                        stream_key=stream_key,
                        fence=0,
                        updated_at=now,
                    )
                    session.add(pointer)
                    session.flush()
                old_publication_id = pointer.active_publication_id
                pointer.fence += 1
                pointer.previous_publication_id = old_publication_id
                pointer.active_publication_id = candidate.publication_id
                pointer.updated_at = now
                candidate.status = "active"
                candidate.fence = pointer.fence
                if old_publication_id and old_publication_id != candidate.publication_id:
                    old = session.get(PublicationVersion, old_publication_id)
                    if old is not None:
                        old.status = "superseded"
                publication_id = candidate.publication_id
                _record_pointer_activation(session, pointer, candidate, now=now)
                session.add(
                    PublicationActivation(
                        activation_id=_uuid(),
                        stream_key=stream_key,
                        publication_id=publication_id,
                        actor=str(actor).strip()[:128] or "operator",
                        reason=reason.strip()[:255],
                        fence=int(pointer.fence),
                        created_at=now,
                    )
                )
            elif require_candidate:
                raise ControlPlaneError("publication_candidate_required")
            elif pointer is not None and pointer.active_publication_id:
                # Compatibility-only direct callers may re-enable an already
                # bound stream.  Operator/API activation always takes the
                # candidate path above.
                publication_id = pointer.active_publication_id
            row.enabled = True
            return row

    def enqueue(
        self,
        stream_key: str,
        *,
        season: str,
        cutoff: datetime,
        manifest_id: str | None = None,
        session: Session | None = None,
    ) -> CompositionJob:
        """Create one idempotent composition job for a stream/cutoff."""
        now = self.clock()
        with self._session_scope(session) as session:
            existing_query = select(CompositionJob).where(
                CompositionJob.stream_key == stream_key,
                CompositionJob.season == season,
                CompositionJob.cutoff == _aware(cutoff),
            )
            existing = session.scalar(existing_query)
            if existing is not None:
                return existing
            row = CompositionJob(
                job_id=_uuid(),
                stream_key=stream_key,
                manifest_id=manifest_id,
                season=season,
                cutoff=_aware(cutoff),
                status="queued",
                attempts=0,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        return row

    def enqueue_for_observation(
        self,
        observation_type: str,
        *,
        season: str,
        cutoff: datetime,
        manifest_id: str | None = None,
        window: str | None = None,
        session: Session | None = None,
    ) -> int:
        with self._session_scope(session) as session:
            streams = session.scalars(
                select(PublicationStream).where(PublicationStream.enabled.is_(True))
            ).all()
            matching = [
                stream.stream_key
                for stream in streams
                if observation_type in set(json.loads(stream.required_observations))
                and (
                    window is None
                    or not set(json.loads(stream.supported_windows))
                    or window in set(json.loads(stream.supported_windows))
                )
            ]
            for stream_key in matching:
                if stream_key not in NBA_PUBLICATION_STREAM_KEYS | PLAYER_DIET_OBSERVATION_STREAM_KEYS:
                    # Ledger streams carry per-game lineage and requeue
                    # through reconcile_pending.
                    self.enqueue(
                        stream_key, season=season, cutoff=cutoff, manifest_id=manifest_id, session=session
                    )
                    continue
                # These streams compose from every accepted observation at
                # compose time, so a new one is new input.  The worker holds
                # the job row from claim to completion; holding it here until
                # this acceptance commits orders the two.  A composition that
                # already holds it makes this upload retry later instead of
                # waiting: a wait can outlast the collector's lease and lose
                # the observation.
                job_query = select(CompositionJob).where(
                    CompositionJob.stream_key == stream_key,
                    CompositionJob.season == season,
                    CompositionJob.cutoff == _aware(cutoff),
                )
                job = session.scalar(job_query.with_for_update(skip_locked=True))
                if job is None:
                    if session.scalar(job_query) is not None:
                        raise ControlPlaneError(
                            "collector_busy", retry_after_seconds=COMPOSITION_BUSY_RETRY_SECONDS
                        )
                    self.enqueue(
                        stream_key, season=season, cutoff=cutoff, manifest_id=manifest_id, session=session
                    )
                elif job.status in {"failed", "succeeded"}:
                    # New input is not a retry, so only a failed job counts
                    # an attempt.
                    job.attempts = int(job.attempts or 0) + int(job.status == "failed")
                    job.status = "queued"
                    job.last_error = None
                    job.updated_at = self.clock()
                    job.generation = int(job.generation or 1) + 1
                    job.claimed_generation = None
                    if manifest_id is not None:
                        job.manifest_id = manifest_id
        return len(matching)

    def retry(self, job_id: str, *, reason: str, session: Session | None = None) -> CompositionJob:
        if len(reason.strip()) < 3:
            raise ControlPlaneError("reason_required")
        now = self.clock()
        with self._session_scope(session) as session:
            row = session.get(CompositionJob, job_id)
            if row is None:
                raise ControlPlaneError("composition_not_found")
            if row.status not in {"failed", "queued"}:
                raise ControlPlaneError("composition_not_retryable")
            row.status, row.attempts, row.updated_at, row.last_error = "queued", row.attempts + 1, now, None
        return row

    def reconcile_pending(self, *, season: str, cutoff: datetime, limit: int = 100) -> int:
        """Queue accepted lineage that has not reached a composition yet.

        A succeeded job is not proof that every later accepted correction was
        composed.  Compare each accepted canonical-game observation with the
        job's keyed source/game evidence and requeue the same durable row when
        a newer observation is absent.  The generation bump gives a running
        worker the same CAS protection as the ingestion correction sink.
        """
        cutoff = _aware(cutoff)
        # Import lazily to keep the correction queue's stream authority shared
        # without introducing a module-load cycle (the queue publishes through
        # this service).
        from app.services.ledger_materialization import LedgerCorrectionQueue

        with self.session() as session, session.begin():
            streams = session.scalars(
                select(PublicationStream).where(
                    or_(
                        PublicationStream.enabled.is_(True),
                        PublicationStream.stream_key.in_(LedgerCorrectionQueue.STREAMS),
                    )
                )
            ).all()
            candidates: list[tuple[str, str]] = []
            for stream in streams:
                required = set(json.loads(stream.required_observations))
                if not required:
                    continue
                observation_provider = "pbp" if stream.provider == "ledger" else stream.provider
                observations = session.scalars(
                    select(CollectionObservation).where(
                        CollectionObservation.season == season,
                        CollectionObservation.cutoff == cutoff,
                        CollectionObservation.provider == observation_provider,
                        CollectionObservation.manifest_id.is_not(None),
                    )
                ).all()
                for manifest_id in sorted(
                    {
                        row.manifest_id
                        for row in observations
                        if row.observation_type in required and row.manifest_id
                    }
                ):
                    candidates.append((stream.stream_key, str(manifest_id)))
            count = 0
            for stream_key, manifest_id in sorted(candidates):
                if count >= min(max(limit, 1), 1000):
                    break
                stream = session.get(PublicationStream, stream_key)
                if stream is None:
                    continue
                required_observations = json.loads(stream.required_observations)
                observation_provider = "pbp" if stream.provider == "ledger" else stream.provider
                matching = [
                    row
                    for row in session.scalars(
                        select(CollectionObservation).where(
                            CollectionObservation.season == season,
                            CollectionObservation.cutoff == cutoff,
                            CollectionObservation.manifest_id == manifest_id,
                            CollectionObservation.observation_type.in_(required_observations),
                        )
                    ).all()
                    if row.provider == observation_provider
                ]
                matching_game_ids = tuple(
                    sorted(
                        {
                            str(_safe_json_mapping(row.scope).get("game_id") or "")
                            for row in matching
                            if _safe_json_mapping(row.scope).get("game_id")
                        }
                    )
                )
                canonical_rows = (
                    session.execute(
                        select(
                            CanonicalGameLedgerGame.game_id,
                            CanonicalGameLedgerGame.source_observation_id,
                            CanonicalGameLedgerGame.checksum,
                        ).where(CanonicalGameLedgerGame.game_id.in_(matching_game_ids))
                    ).all()
                    if matching_game_ids
                    else ()
                )
                canonical_source_ids = {
                    str(row.game_id): str(row.source_observation_id) for row in canonical_rows
                }
                canonical_checksums = {str(row.game_id): str(row.checksum) for row in canonical_rows}
                attached_observation_ids = (
                    {
                        (str(row.game_id), str(row.observation_id))
                        for row in session.execute(
                            select(
                                LedgerObservationEvidence.game_id,
                                LedgerObservationEvidence.observation_id,
                            ).where(
                                LedgerObservationEvidence.observation_id.in_(
                                    tuple(str(row.observation_id) for row in matching)
                                ),
                            )
                        ).all()
                    }
                    if matching
                    else set()
                )
                # A manifest observation is only composition evidence after it
                # has supplied the canonical game that the current ledger row
                # represents.  A staged observation with the same game scope
                # is not allowed to borrow the current ledger checksum merely
                # because it shares a manifest and cutoff.
                matching = tuple(
                    observation
                    for observation in matching
                    if (game_id := str(_safe_json_mapping(observation.scope).get("game_id") or ""))
                    and canonical_checksums.get(game_id)
                    and str(observation.observation_id) == canonical_source_ids.get(game_id)
                    and (game_id, str(observation.observation_id)) in attached_observation_ids
                )
                # One game can retain many immutable accepted observations.
                # Reconciliation compares the pending job with the latest
                # accepted observation for each game, never with every
                # superseded source in the audit table.  Otherwise a queued
                # correction for game A would be perpetually re-enqueued by
                # A's original observation after the source list was narrowed
                # to the actual pending correction.
                latest_matching: dict[str, CollectionObservation] = {}
                for observation in matching:
                    scope = _safe_json_mapping(observation.scope)
                    identity = str(scope.get("game_id") or observation.observation_id)
                    previous = latest_matching.get(identity)
                    if previous is None:
                        latest_matching[identity] = observation
                        continue
                    previous_at = _aware(previous.accepted_at or previous.retrieved_at)
                    observation_at = _aware(observation.accepted_at or observation.retrieved_at)
                    canonical_source_id = canonical_source_ids.get(identity)
                    if (
                        observation_at,
                        str(observation.observation_id) == canonical_source_id,
                        str(observation.observation_id),
                    ) > (
                        previous_at,
                        str(previous.observation_id) == canonical_source_id,
                        str(previous.observation_id),
                    ):
                        latest_matching[identity] = observation
                matching = tuple(latest_matching.values())
                selected_game_ids = _completed_ledger_l15_game_ids(
                    session,
                    stream=stream,
                    season=season,
                    cutoff=cutoff,
                )
                if selected_game_ids is not None:
                    matching = tuple(
                        observation
                        for observation in matching
                        if not (game_id := str(_safe_json_mapping(observation.scope).get("game_id") or ""))
                        or game_id in selected_game_ids
                    )
                created = False
                job = session.scalar(
                    select(CompositionJob)
                    .where(
                        CompositionJob.stream_key == stream_key,
                        CompositionJob.season == season,
                        CompositionJob.cutoff == cutoff,
                    )
                    .with_for_update()
                )
                if job is None and not matching:
                    continue
                if job is None:
                    now = self.clock()
                    job = CompositionJob(
                        job_id=_uuid(),
                        stream_key=stream_key,
                        manifest_id=manifest_id,
                        season=season,
                        cutoff=cutoff,
                        status="queued",
                        attempts=0,
                        created_at=now,
                        updated_at=now,
                        generation=1,
                    )
                    session.add(job)
                    session.flush()
                    created = True
                # A succeeded job's pending lineage is deliberately cleared
                # after composition.  Its audit lives on immutable
                # PublicationObservation rows.  Compare the latest accepted
                # source IDs with that audit: an exact replay is already
                # represented and does nothing, while a newer accepted source
                # must still requeue even when an older publication is active.
                composed_source_ids = set(
                    session.scalars(
                        select(
                            PublicationObservation.observation_id,
                        )
                        .join(
                            PublicationVersion,
                            PublicationVersion.publication_id == PublicationObservation.publication_id,
                        )
                        .where(
                            PublicationVersion.stream_key == stream_key,
                            PublicationVersion.season == season,
                            PublicationVersion.cutoff == cutoff,
                        )
                    )
                )
                latest_source_ids = {str(observation.observation_id) for observation in matching}
                if job.status == "succeeded" and (
                    (selected_game_ids is not None and not latest_source_ids)
                    or (latest_source_ids and latest_source_ids <= composed_source_ids)
                ):
                    continue
                was_failed = job.status == "failed"
                represented_sources = set(_safe_json_values(job.source_observation_ids))
                represented_games = set(_safe_json_values(job.trigger_game_ids))
                if not represented_games and job.trigger_game_id:
                    represented_games.add(str(job.trigger_game_id))
                evidence = _safe_json_mapping(job.ledger_evidence)
                source_ids = set(represented_sources)
                trigger_ids = set(represented_games)
                affected_team_ids = set(_safe_json_values(job.affected_team_ids))
                uncomposed = False
                for observation in matching:
                    source_id = str(observation.observation_id)
                    scope = _safe_json_mapping(observation.scope)
                    game_id = str(scope.get("game_id") or "")
                    if not source_id:
                        continue
                    current_game = None
                    if game_id:
                        current_game = session.scalar(
                            select(CanonicalGameLedgerGame).where(
                                CanonicalGameLedgerGame.game_id == game_id,
                            )
                        )
                    # A source ID can be retained while its keyed checksum
                    # is stale (or its raw-only replacement changed).  Do
                    # not treat the source list alone as proof of a
                    # composed correction.
                    if source_id in source_ids and (
                        current_game is None or evidence.get(game_id) == str(current_game.checksum)
                    ):
                        continue
                    uncomposed = True
                    source_ids.add(source_id)
                    if game_id:
                        trigger_ids.add(game_id)
                        if current_game is not None:
                            evidence[game_id] = str(current_game.checksum)
                            team_ids = session.scalars(
                                select(CanonicalGameLedgerTeamFact.team_id).where(
                                    CanonicalGameLedgerTeamFact.game_id == game_id,
                                )
                            ).all()
                            affected_team_ids.update(str(team_id) for team_id in team_ids)
                if job.status == "failed" or uncomposed:
                    now = self.clock()
                    job.status = "queued"
                    job.attempts = int(job.attempts or 0) + int(was_failed)
                    job.updated_at = now
                    job.last_error = None
                    job.manifest_id = manifest_id
                    job.trigger_game_ids = json.dumps(sorted(trigger_ids), separators=(",", ":"))
                    job.trigger_game_id = (
                        next(iter(sorted(trigger_ids)), None) if len(trigger_ids) == 1 else None
                    )
                    job.affected_team_ids = json.dumps(sorted(affected_team_ids), separators=(",", ":"))
                    job.source_observation_ids = json.dumps(sorted(source_ids), separators=(",", ":"))
                    job.ledger_evidence = json.dumps(
                        dict(sorted(evidence.items())), sort_keys=True, separators=(",", ":")
                    )
                    job.ledger_checksum = (
                        next(iter(evidence.values()))
                        if len(evidence) == 1
                        else _checksum(job.ledger_evidence)
                        if evidence
                        else job.ledger_checksum
                    )
                    job.game_set_checksum = (
                        _checksum(json.dumps(sorted(trigger_ids), separators=(",", ":")))
                        if trigger_ids
                        else job.game_set_checksum
                    )
                    job.recomposition_reason = (
                        "correction"
                        if uncomposed
                        else (job.recomposition_reason or "scheduled_reconciliation")
                    )
                    if not created:
                        job.generation = int(job.generation or 1) + 1
                    job.claimed_generation = None
                    count += 1
            return count

    def _prepare_publication_candidate(
        self,
        session: Session,
        *,
        stream_key: str,
        season: str,
        cutoff: datetime,
        payload: Any,
        manifest_id: str | None = None,
        ledger_provenance: Mapping[str, str | None] | None = None,
    ) -> _PublicationCandidate:
        """Derive and validate one replacement without touching any pointer.

        Preparation is separated from advancement so a grouped repair can
        prove every member composes and validates before the first pointer
        moves.  It reads evidence and governance only.
        """

        encoded = _json(payload)
        stream = session.get(PublicationStream, stream_key)
        if stream is None or not stream.enabled:
            raise ControlPlaneError("stream_unavailable")
        provenance_ids = (
            self._assert_ledger_provenance(
                session,
                season=season,
                cutoff=_aware(cutoff),
                provenance=ledger_provenance,
                manifest_id=manifest_id,
            )
            if ledger_provenance is not None
            else self._assert_completeness(
                session,
                stream,
                season=season,
                cutoff=_aware(cutoff),
                manifest_id=manifest_id,
            )
        )
        expected_game_ids_by_team = None
        expected_l15_date_from_by_team = None
        authority = None
        if stream_key in NBA_PUBLICATION_STREAM_KEYS:
            try:
                authority = resolve_publication_authority(
                    session,
                    season=season,
                    cutoff=_aware(cutoff),
                    manifest_id=manifest_id,
                )
            except PublicationGovernanceUnavailable as error:
                raise ControlPlaneError("publication_governance_unavailable") from error
            if _requires_team_window_expectation(stream_key):
                try:
                    expected_game_ids_by_team = resolve_governed_team_game_ids(
                        self.l15_expectation_resolver,
                        season,
                        _aware(cutoff),
                        window=("l15" if stream_key.endswith("_l15") else "season"),
                        manifest_id=authority.manifest_id,
                        event_catalog_publication_id=(authority.event_catalog_publication_id),
                        event_catalog_checksum=authority.event_catalog_checksum,
                    )
                except PublicationGovernanceUnavailable as error:
                    raise ControlPlaneError("publication_governance_unavailable") from error
            if stream_key.endswith("_l15") and provenance_ids:
                try:
                    expected_l15_date_from_by_team = resolve_governed_l15_date_from_by_team(
                        self.l15_expectation_resolver,
                        season,
                        _aware(cutoff),
                        manifest_id=authority.manifest_id,
                        event_catalog_publication_id=(authority.event_catalog_publication_id),
                        event_catalog_checksum=authority.event_catalog_checksum,
                    )
                except PublicationGovernanceUnavailable as error:
                    raise ControlPlaneError("publication_governance_unavailable") from error
            try:
                derived_payload = _compose_nba_observation_payload(
                    session,
                    stream=stream,
                    stream_key=stream_key,
                    season=season,
                    cutoff=_aware(cutoff),
                    manifest_id=authority.manifest_id,
                    provenance_ids=provenance_ids,
                    expected_game_ids_by_team=expected_game_ids_by_team or {},
                    expected_l15_date_from_by_team=expected_l15_date_from_by_team,
                    season_complete=(
                        publication_base_for_stream(stream_key) == "play_types"
                        and resolve_governed_season_is_complete(
                            self.l15_expectation_resolver,
                            season,
                            _aware(cutoff),
                            manifest_id=authority.manifest_id,
                            event_catalog_publication_id=authority.event_catalog_publication_id,
                            event_catalog_checksum=authority.event_catalog_checksum,
                        )
                    ),
                )
            except _ProviderWindowUnavailable as error:
                raise ControlPlaneError(str(error)) from error
            except ValueError as error:
                raise ControlPlaneError("publication_candidate_invalid") from error
            if payload is not None and not hmac.compare_digest(
                canonical_publication_json(payload),
                canonical_publication_json(derived_payload),
            ):
                raise ControlPlaneError("publication_candidate_invalid")
            payload = derived_payload
            encoded = _json(payload)
            _validate_activation_candidate_payload(
                stream_key,
                encoded,
                season=season,
                expected_game_ids_by_team=expected_game_ids_by_team,
            )
        elif stream_key in PLAYER_DIET_OBSERVATION_STREAM_KEYS:
            if not manifest_id:
                raise ControlPlaneError("publication_governance_unavailable")
            # The same authority the opponent streams bind, so the player
            # version records which manifest and Event Catalog authorized it.
            try:
                authority = resolve_publication_authority(
                    session,
                    season=season,
                    cutoff=_aware(cutoff),
                    manifest_id=manifest_id,
                )
            except PublicationGovernanceUnavailable as error:
                raise ControlPlaneError("publication_governance_unavailable") from error
            if stream_key == "grouped_shot_types":
                try:
                    expected_game_ids_by_team = resolve_governed_team_game_ids(
                        self.l15_expectation_resolver,
                        season,
                        _aware(cutoff),
                        window="season",
                        manifest_id=authority.manifest_id,
                        event_catalog_publication_id=authority.event_catalog_publication_id,
                        event_catalog_checksum=authority.event_catalog_checksum,
                    )
                except PublicationGovernanceUnavailable as error:
                    raise ControlPlaneError("publication_governance_unavailable") from error
            try:
                derived_payload = _compose_player_diet_observation_payload(
                    session,
                    stream=stream,
                    stream_key=stream_key,
                    season=season,
                    cutoff=_aware(cutoff),
                    manifest_id=authority.manifest_id,
                    provenance_ids=provenance_ids,
                    expected_game_ids_by_team=expected_game_ids_by_team,
                )
            except _ProviderWindowUnavailable as error:
                raise ControlPlaneError(str(error)) from error
            except ValueError as error:
                raise ControlPlaneError("publication_candidate_invalid") from error
            # A caller that supplied its own payload must have derived exactly
            # what the evidence says, byte for byte, or it does not publish.
            if payload is not None and not hmac.compare_digest(
                canonical_publication_json(payload),
                canonical_publication_json(derived_payload),
            ):
                raise ControlPlaneError("publication_candidate_invalid")
            payload = derived_payload
            encoded = _json(payload)
            _validate_activation_candidate_payload(
                stream_key,
                encoded,
                season=season,
            )
        return _PublicationCandidate(
            encoded=encoded,
            payload=payload,
            provenance_ids=provenance_ids,
            authority=authority,
        )

    def compose(
        self,
        stream_key: str,
        *,
        season: str,
        cutoff: datetime,
        payload: Any,
        expected_fence: int | None = None,
        reason: str | None = None,
        manifest_id: str | None = None,
        ledger_provenance: Mapping[str, str | None] | None = None,
        session: Session | None = None,
        _pointer_expectation: tuple[int, str | None] | None = None,
        _composition_job_id: str | None = None,
    ) -> PublicationVersion:
        now = self.clock()
        with self._session_scope(session) as session:
            candidate = self._prepare_publication_candidate(
                session,
                stream_key=stream_key,
                season=season,
                cutoff=cutoff,
                payload=payload,
                manifest_id=manifest_id,
                ledger_provenance=ledger_provenance,
            )
            return self._compose_active_in_session(
                session,
                stream_key=stream_key,
                season=season,
                cutoff=cutoff,
                encoded=candidate.encoded,
                payload=candidate.payload,
                expected_fence=expected_fence,
                reason=reason,
                provenance_ids=candidate.provenance_ids,
                now=now,
                provenance=ledger_provenance,
                authority=candidate.authority,
                _pointer_expectation=_pointer_expectation,
                composition_job_id=_composition_job_id,
            )

    def _compose_active_in_session(
        self,
        session: Session,
        *,
        stream_key: str,
        season: str,
        cutoff: datetime,
        encoded: str,
        payload: Any,
        expected_fence: int | None,
        reason: str | None,
        provenance_ids: set[str],
        now: datetime,
        provenance: Mapping[str, str | None] | None = None,
        derive_expected_fence_from_lock: bool = False,
        corrected_provenance: Mapping[str, str] | None = None,
        authority=None,
        manifest_id: str | None = None,
        discard_rollback_target: bool = False,
        _pointer_expectation: tuple[int, str | None] | None = None,
        composition_job_id: str | None = None,
    ) -> PublicationVersion:
        """Advance one stream's fenced pointer to a prepared replacement.

        ``discard_rollback_target`` is the repair-group case: the displaced
        version is the defect, so it must not become the stream's rollback
        target and an identical payload must not short-circuit the advance.
        """

        # Stream, then pointer, then versions: the stream lock is what orders a
        # first composition (which creates the pointer) against a prune.
        stream = session.scalar(
            select(PublicationStream)
            .where(PublicationStream.stream_key == stream_key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if stream is None or not stream.enabled:
            raise ControlPlaneError("stream_unavailable")
        _refuse_empty_league_publication(stream, payload)
        pointer = session.scalar(
            select(PublicationPointer)
            .where(PublicationPointer.stream_key == stream_key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if derive_expected_fence_from_lock:
            expected_fence = pointer.fence if pointer is not None else 0
        if not discard_rollback_target and pointer is not None and pointer.active_publication_id:
            current = session.get(PublicationVersion, pointer.active_publication_id)
            if (
                current is not None
                and current.season == season
                and _aware(current.cutoff) == _aware(cutoff)
                and current.checksum == publication_payload_checksum(encoded)
                and (provenance is not None or current.reason == reason)
                and (
                    provenance is None
                    or self._publication_provenance_matches(session, current.publication_id, provenance)
                )
                and (
                    authority is None
                    or (
                        current.manifest_id == authority.manifest_id
                        and current.event_catalog_publication_id == authority.event_catalog_publication_id
                        and current.event_catalog_checksum == authority.event_catalog_checksum
                    )
                )
            ):
                if expected_fence is not None and pointer.fence != expected_fence:
                    raise ControlPlaneError("stale_composition")
                self._invalidate_corrected_ledger_versions(
                    session,
                    stream_key=stream_key,
                    season=season,
                    corrected_provenance=corrected_provenance,
                    keep_publication_id=current.publication_id,
                    now=now,
                )
                return current
        if pointer is None:
            if _pointer_expectation not in (None, (0, None)):
                raise ControlPlaneError("stale_composition")
            if expected_fence not in (None, 0):
                raise ControlPlaneError("stale_composition")
            pointer = PublicationPointer(stream_key=stream_key, fence=0, updated_at=now)
            session.add(pointer)
            try:
                session.flush()
            except IntegrityError as error:
                raise ControlPlaneError("stale_composition") from error
        elif _pointer_expectation is not None:
            if (int(pointer.fence), pointer.active_publication_id) != _pointer_expectation:
                raise ControlPlaneError("stale_composition")
            expected_fence = _pointer_expectation[0]
        elif expected_fence is None:
            raise ControlPlaneError("expected_fence_required")
        if expected_fence is not None and pointer.fence != expected_fence:
            raise ControlPlaneError("stale_composition")
        if not discard_rollback_target and pointer.active_publication_id:
            # A bound stream advances on its own only within the published
            # season.  Any other season is held as an inactive candidate
            # until an operator cutover moves the cohort together.  With no
            # published season yet, it may advance only within its own.
            published_season = _published_season(session)
            active = session.get(PublicationVersion, pointer.active_publication_id)
            active_season = active.season if active is not None else None
            allowed_season = published_season if published_season is not None else active_season
            hold_reason = None
            if season != allowed_season:
                hold_reason = "season_held"
            elif (
                stream_key in NBA_PUBLICATION_STREAM_KEYS | PLAYER_DIET_OBSERVATION_STREAM_KEYS
                and active_season == season
                and _aware(active.cutoff) > _aware(cutoff)
            ):
                # A job requeued for an earlier cutoff can drain after a later
                # one, a promoted repair included, has taken the pointer.
                hold_reason = "earlier_cutoff"
            elif active_season != season and not self._readiness_rule_holds(
                stream_key, season=season, cutoff=cutoff, authority=authority
            ):
                # A trailing family takes the Published Season only once its
                # Readiness Rule holds; until then it keeps serving its last.
                hold_reason = NOT_READY_REASON
            if hold_reason is not None:
                held = self._hold_candidate_in_session(
                    session,
                    stream=stream,
                    season=season,
                    cutoff=cutoff,
                    encoded=encoded,
                    payload=payload,
                    reason=reason,
                    provenance_ids=provenance_ids,
                    provenance=provenance,
                    corrected_provenance=corrected_provenance,
                    authority=authority,
                    manifest_id=manifest_id,
                    published_season=published_season,
                    composition_job_id=composition_job_id,
                    hold_reason=hold_reason,
                    now=now,
                )
                if hold_reason == "earlier_cutoff":
                    # Only the season's newest cutoff is promotable.
                    held.status = "superseded"
                return held
        old = pointer.active_publication_id
        next_version = (
            session.scalar(
                select(PublicationVersion.version)
                .where(
                    PublicationVersion.stream_key == stream_key,
                    PublicationVersion.season == season,
                )
                .order_by(PublicationVersion.version.desc())
                .limit(1)
            )
            or 0
        )
        pointer.fence += 1
        publication = PublicationVersion(
            publication_id=_uuid(),
            stream_key=stream_key,
            season=season,
            cutoff=_aware(cutoff),
            version=int(next_version) + 1,
            status="active",
            checksum=publication_payload_checksum(encoded),
            payload=encoded,
            manifest_id=authority.manifest_id if authority else None,
            event_catalog_publication_id=(authority.event_catalog_publication_id if authority else None),
            event_catalog_checksum=(authority.event_catalog_checksum if authority else None),
            created_at=now,
            reason=reason,
            fence=pointer.fence,
        )
        session.add(publication)
        session.flush()
        _write_publication_projection(session, publication, payload)
        _add_publication_evidence(
            session,
            stream_key=stream_key,
            publication_id=publication.publication_id,
            provenance_ids=provenance_ids,
            payload=payload,
            now=now,
        )
        stale_versions = session.scalars(
            select(PublicationVersion).where(
                PublicationVersion.stream_key == stream_key,
                PublicationVersion.season == season,
                PublicationVersion.cutoff == _aware(cutoff),
                PublicationVersion.publication_id != publication.publication_id,
                PublicationVersion.status.in_(("active", "candidate")),
            )
        ).all()
        for previous in stale_versions:
            previous.status = "superseded"
        pointer.previous_publication_id, pointer.active_publication_id, pointer.updated_at = (
            None if discard_rollback_target else old,
            publication.publication_id,
            now,
        )
        _record_pointer_activation(session, pointer, publication, now=now)
        self._invalidate_corrected_ledger_versions(
            session,
            stream_key=stream_key,
            season=season,
            corrected_provenance=corrected_provenance,
            keep_publication_id=publication.publication_id,
            now=now,
        )
        session.flush()
        return publication

    def _hold_candidate_in_session(
        self,
        session: Session,
        *,
        stream: PublicationStream,
        season: str,
        cutoff: datetime,
        encoded: str,
        payload: Any,
        reason: str | None,
        provenance_ids: set[str],
        provenance: Mapping[str, str | None] | None,
        corrected_provenance: Mapping[str, str] | None,
        authority,
        published_season: str | None,
        composition_job_id: str | None,
        now: datetime,
        hold_reason: str = "season_held",
        manifest_id: str | None = None,
    ) -> PublicationVersion:
        """Store a composition the pointer may not take yet as its held candidate.

        That is a composition for another season, or (``hold_reason``
        ``serving_season_not_ready``) one for the Published Season of a
        trailing family whose Readiness Rule does not hold yet, or
        (``earlier_cutoff``) one older than the cutoff the pointer serves in
        its own season, which the caller supersedes.  The pointer does not
        move.  Only the newest governed cutoff of a
        season is promotable, so of the stream's candidates for that season
        the latest ``(cutoff, version)`` stays a candidate and every other is
        superseded -- a delayed composition of an earlier cutoff never
        displaces a later one.  An identical recomposition returns the
        existing candidate.  Every hold, including that one, is recorded as a
        ``publication.held`` audit event naming the composition job.
        """

        stream_key = stream.stream_key
        if stream.provider == "ledger" and provenance is not None:
            candidate = self.compose_inactive_ledger(
                stream_key,
                season=season,
                cutoff=cutoff,
                payload=payload,
                provenance=provenance,
                reason=reason or "held ledger composition",
                corrected_provenance=corrected_provenance,
                session=session,
                manifest_id=manifest_id,
            )
        else:
            candidate = self._store_candidate_in_session(
                session,
                stream_key=stream_key,
                season=season,
                cutoff=cutoff,
                encoded=encoded,
                payload=payload,
                reason=reason,
                provenance_ids=provenance_ids,
                authority=authority,
                now=now,
            )
        session.flush()
        held = list(
            session.scalars(
                select(PublicationVersion)
                .where(
                    PublicationVersion.stream_key == stream_key,
                    PublicationVersion.season == season,
                    PublicationVersion.status == "candidate",
                )
                .order_by(
                    PublicationVersion.cutoff.desc(),
                    PublicationVersion.version.desc(),
                )
            )
        )
        for earlier in held[1:]:
            earlier.status = "superseded"
        _add_audit(
            session,
            actor="composition",
            action="publication.held",
            resource=stream_key,
            reason=hold_reason,
            details={
                "season": season,
                "published_season": published_season,
                "publication_id": candidate.publication_id,
                "cutoff": _iso(_aware(candidate.cutoff)),
                "composition_job_id": composition_job_id,
            },
            created_at=now,
        )
        session.flush()
        return candidate

    def _readiness_rule_holds(
        self,
        stream_key: str,
        *,
        season: str,
        cutoff: datetime,
        authority=None,
    ) -> bool:
        """Whether ``stream_key``'s family may take ``season`` at this cutoff.

        Counts each team's governed games at the composition's own cutoff and
        authority.  Governance that cannot be read keeps the family trailing.
        """

        rule = readiness_rule(stream_key)
        if rule is None or not rule.trails:
            return True
        try:
            game_ids_by_team = resolve_governed_team_game_ids(
                self.l15_expectation_resolver,
                season,
                _aware(cutoff),
                window="season",
                manifest_id=authority.manifest_id if authority else None,
                event_catalog_publication_id=(authority.event_catalog_publication_id if authority else None),
                event_catalog_checksum=authority.event_catalog_checksum if authority else None,
            )
        except PublicationGovernanceUnavailable:
            return False
        return rule.holds(game_ids_by_team)

    @staticmethod
    def _store_candidate_in_session(
        session: Session,
        *,
        stream_key: str,
        season: str,
        cutoff: datetime,
        encoded: str,
        payload: Any,
        reason: str | None,
        provenance_ids: set[str],
        authority,
        now: datetime,
    ) -> PublicationVersion:
        """Persist one inactive, authority-bound candidate for an observation stream."""

        checksum = publication_payload_checksum(encoded)
        manifest_id = authority.manifest_id if authority else None
        catalog_id = authority.event_catalog_publication_id if authority else None
        catalog_checksum = authority.event_catalog_checksum if authority else None
        replaceable = list(
            session.scalars(
                select(PublicationVersion)
                .where(
                    PublicationVersion.stream_key == stream_key,
                    PublicationVersion.season == season,
                    PublicationVersion.cutoff == _aware(cutoff),
                    PublicationVersion.status == "candidate",
                )
                .order_by(PublicationVersion.version.desc())
            )
        )
        existing = replaceable[0] if replaceable else None
        if existing is not None and (
            existing.checksum,
            existing.manifest_id,
            existing.event_catalog_publication_id,
            existing.event_catalog_checksum,
        ) == (checksum, manifest_id, catalog_id, catalog_checksum):
            return existing
        for stale in replaceable:
            stale.status = "superseded"
        next_version = (
            session.scalar(
                select(PublicationVersion.version)
                .where(
                    PublicationVersion.stream_key == stream_key,
                    PublicationVersion.season == season,
                )
                .order_by(PublicationVersion.version.desc())
                .limit(1)
            )
            or 0
        )
        candidate = PublicationVersion(
            publication_id=_uuid(),
            stream_key=stream_key,
            season=season,
            cutoff=_aware(cutoff),
            version=int(next_version) + 1,
            status="candidate",
            checksum=checksum,
            payload=encoded,
            manifest_id=manifest_id,
            event_catalog_publication_id=catalog_id,
            event_catalog_checksum=catalog_checksum,
            created_at=now,
            reason=reason,
            fence=0,
        )
        session.add(candidate)
        session.flush()
        _write_publication_projection(session, candidate, payload)
        _add_publication_evidence(
            session,
            stream_key=stream_key,
            publication_id=candidate.publication_id,
            provenance_ids=provenance_ids,
            payload=payload,
            now=now,
        )
        return candidate

    @staticmethod
    def _invalidate_corrected_ledger_versions(
        session: Session,
        *,
        stream_key: str,
        season: str,
        corrected_provenance: Mapping[str, str] | None,
        keep_publication_id: str,
        now: datetime,
    ) -> None:
        """Make every stale candidate containing corrected game evidence inert."""

        corrected_sources_by_game = {
            str(game_id): str(source_id)
            for source_id, game_id in (corrected_provenance or {}).items()
            if str(game_id) and str(source_id)
        }
        if not corrected_sources_by_game:
            return
        # Lock the pointer before enumerating anything.  A concurrent rollback
        # or composition also takes this lock first, so it either committed
        # before the enumeration below (and is seen) or waits until this
        # correction commits (and then sees the corrected pointer).  Callers
        # hold the stream row, if any, first; the order is always stream, then
        # pointer, then versions.
        pointer = _lock_pointer(session, stream_key)
        versions = list(
            session.scalars(
                select(PublicationVersion).where(
                    PublicationVersion.stream_key == stream_key,
                    PublicationVersion.season == season,
                    PublicationVersion.publication_id != keep_publication_id,
                    or_(
                        PublicationVersion.status.in_(("active", "candidate")),
                        # The rollback target, whatever its status or revocation: a
                        # rollback would clone it into fresh authority.
                        PublicationVersion.publication_id
                        == (pointer.previous_publication_id if pointer is not None else None),
                        # A publication that once served stays reachable through the
                        # retained history whatever its status became afterwards.
                        PublicationVersion.publication_id.in_(
                            select(PublicationPointerHistory.publication_id).where(
                                PublicationPointerHistory.stream_key == stream_key,
                                PublicationPointerHistory.revoked_at.is_(None),
                            )
                        ),
                    ),
                )
            )
        )
        if not versions:
            return
        version_ids = {version.publication_id for version in versions}
        lineage_by_publication: dict[str, dict[str, str]] = {
            publication_id: {} for publication_id in version_ids
        }
        lineage_rows = session.execute(
            select(
                PublicationObservation.publication_id,
                PublicationObservation.observation_id,
                CollectionObservation.scope,
            )
            .join(
                CollectionObservation,
                CollectionObservation.observation_id == PublicationObservation.observation_id,
            )
            .where(
                PublicationObservation.publication_id.in_(version_ids),
            )
        ).all()
        for publication_id, observation_id, raw_scope in lineage_rows:
            try:
                scope = json.loads(raw_scope)
            except (TypeError, ValueError):
                continue
            if not isinstance(scope, Mapping):
                continue
            game_id = str(scope.get("game_id") or "")
            if game_id:
                lineage_by_publication[str(publication_id)][game_id] = str(observation_id)
        stale_ids = {
            version.publication_id
            for version in versions
            if any(
                game_id in lineage_by_publication[version.publication_id]
                and lineage_by_publication[version.publication_id][game_id] != corrected_source_id
                for game_id, corrected_source_id in corrected_sources_by_game.items()
            )
        }
        for version in versions:
            if version.publication_id in stale_ids and version.status in (
                "active",
                "candidate",
            ):
                version.status = "superseded"
        if not stale_ids:
            return
        if pointer is not None and pointer.active_publication_id in stale_ids:
            pointer.active_publication_id = None
            pointer.fence = int(pointer.fence or 0) + 1
            pointer.updated_at = now
        if pointer is not None and (
            pointer.previous_publication_id in stale_ids or pointer.active_publication_id is None
        ):
            # A rollback would clone this target into fresh, unrevoked
            # authority, resurrecting the evidence the correction withdrew.
            pointer.previous_publication_id = None
        _revoke_pointer_history(
            session,
            stream_key,
            stale_ids,
            now=now,
            fence=int(pointer.fence) if pointer is not None else 0,
        )

    def recompose_ledger(
        self,
        stream_key: str,
        *,
        season: str,
        cutoff: datetime,
        payload: Any,
        provenance: Mapping[str, str | None],
        reason: str = "ledger correction",
        manifest_id: str | None = None,
    ) -> PublicationVersion:
        """Activate an idempotent ledger composition or retain a candidate.

        Ledger streams use their accepted canonical-game observations as the
        completeness evidence.  Enabled streams advance under the existing
        publication fence; disabled streams retain the historical candidate
        path used during rehearsal.
        """
        return self.recompose_ledger_batch(
            (
                LedgerPublicationComposition(
                    stream_key=stream_key,
                    season=season,
                    cutoff=cutoff,
                    payload=payload,
                    provenance=provenance,
                    reason=reason,
                    manifest_id=manifest_id,
                    corrected_provenance=(
                        {str(source_id): str(game_id) for source_id, game_id in provenance.items()}
                        if "correction" in reason.lower()
                        else None
                    ),
                ),
            )
        )[0]

    def recompose_ledger_batch(
        self,
        compositions: Sequence[LedgerPublicationComposition],
        *,
        session: Session | None = None,
    ) -> tuple[PublicationVersion, ...]:
        """Lock, validate, and compose ledger streams in one transaction."""
        items = tuple(compositions)
        if not items or len({item.stream_key for item in items}) != len(items):
            raise ControlPlaneError("duplicate_publication_stream")
        now = self.clock()
        with self._session_scope(session) as session:
            results = []
            # Every stream first, then each stream's pointer and versions, so
            # the batch orders against a prune (streams, then pointers).
            _lock_streams(session, (item.stream_key for item in items))
            for item in sorted(items, key=lambda value: value.stream_key):
                stream = session.scalar(
                    select(PublicationStream)
                    .where(PublicationStream.stream_key == item.stream_key)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if stream is None or stream.provider != "ledger":
                    raise ControlPlaneError("stream_unavailable")
                provenance_ids = self._assert_ledger_provenance(
                    session,
                    season=item.season,
                    cutoff=_aware(item.cutoff),
                    provenance=item.provenance,
                    manifest_id=item.manifest_id,
                )
                if stream.enabled:
                    results.append(
                        self._compose_active_in_session(
                            session,
                            stream_key=item.stream_key,
                            season=item.season,
                            cutoff=item.cutoff,
                            encoded=_json(item.payload),
                            payload=item.payload,
                            expected_fence=None,
                            reason=item.reason,
                            provenance_ids=provenance_ids,
                            provenance=item.provenance,
                            now=now,
                            derive_expected_fence_from_lock=True,
                            corrected_provenance=item.corrected_provenance,
                            manifest_id=item.manifest_id,
                            composition_job_id=item.composition_job_id,
                        )
                    )
                else:
                    results.append(
                        self.compose_inactive_ledger(
                            item.stream_key,
                            season=item.season,
                            cutoff=item.cutoff,
                            payload=item.payload,
                            provenance=item.provenance,
                            reason=item.reason,
                            corrected_provenance=item.corrected_provenance,
                            session=session,
                            manifest_id=item.manifest_id,
                        )
                    )
            return tuple(results)

    def compose_inactive_ledger(
        self,
        stream_key: str,
        *,
        season: str,
        cutoff: datetime,
        payload: Any,
        provenance: Mapping[str, str | None],
        reason: str = "historical ledger rehearsal",
        corrected_provenance: Mapping[str, str] | None = None,
        session: Session | None = None,
        manifest_id: str | None = None,
    ) -> PublicationVersion:
        """Persist a non-active governed ledger version with normalized provenance."""

        encoded = _json(payload)
        now = self.clock()
        with self._session_scope(session) as session:
            stream = session.scalar(
                select(PublicationStream)
                .where(PublicationStream.stream_key == stream_key)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if stream is None or stream.provider != "ledger":
                raise ControlPlaneError("inactive_ledger_stream_required")
            _refuse_empty_league_publication(stream, payload)
            self._assert_ledger_provenance(
                session,
                season=season,
                cutoff=_aware(cutoff),
                provenance=provenance,
                manifest_id=manifest_id,
            )
            manifest = composing_ledger_manifest(
                session, season=season, cutoff=cutoff, manifest_id=manifest_id
            )
            manifest_id = str(manifest.manifest_id)
            # Unlike recompose_ledger, this method never advances the
            # publication pointer.  Superseding the pointer's target would
            # strand it on a superseded row and make the stream read as
            # missing, so an enabled stream may replace only its candidates.
            # While the stream is still inactive nothing is served and the
            # pointer is not in play, so a stale active version is replaceable
            # too and must not survive as an activation target.
            replaceable_statuses = ("candidate",) if stream.enabled else ("candidate", "active")
            # Lock the pointer before any version is touched: the first status
            # change below would otherwise be flushed (holding version row
            # locks) ahead of the lock a concurrent rollback already holds.
            _lock_pointer(session, stream_key)
            replaceable = list(
                session.scalars(
                    select(PublicationVersion)
                    .where(
                        PublicationVersion.stream_key == stream_key,
                        PublicationVersion.season == season,
                        PublicationVersion.cutoff == _aware(cutoff),
                        PublicationVersion.status.in_(replaceable_statuses),
                    )
                    .order_by(PublicationVersion.version.desc())
                )
            )
            existing = replaceable[0] if replaceable else None
            if (
                existing is not None
                and existing.checksum == _checksum(encoded)
                and existing.manifest_id == manifest_id
                and existing.event_catalog_publication_id == manifest.event_catalog_publication_id
                and existing.event_catalog_checksum == manifest.event_catalog_checksum
                and self._publication_provenance_matches(
                    session,
                    existing.publication_id,
                    provenance,
                )
            ):
                self._invalidate_corrected_ledger_versions(
                    session,
                    stream_key=stream_key,
                    season=season,
                    corrected_provenance=corrected_provenance,
                    keep_publication_id=existing.publication_id,
                    now=now,
                )
                return existing
            # A corrected complete ledger envelope is the sole activatable
            # truth for this governed cutoff. Preserve prior versions and
            # their immutable audit, but remove every stale target selected
            # above from the state machine before exposing the replacement.
            for stale in replaceable:
                stale.status = "superseded"
            next_version = (
                session.scalar(
                    select(PublicationVersion.version)
                    .where(
                        PublicationVersion.stream_key == stream_key,
                        PublicationVersion.season == season,
                    )
                    .order_by(PublicationVersion.version.desc())
                    .limit(1)
                )
                or 0
            )
            publication = PublicationVersion(
                publication_id=_uuid(),
                stream_key=stream_key,
                season=season,
                cutoff=_aware(cutoff),
                version=int(next_version) + 1,
                status="candidate",
                checksum=publication_payload_checksum(encoded),
                payload=encoded,
                manifest_id=manifest_id,
                event_catalog_publication_id=(manifest.event_catalog_publication_id),
                event_catalog_checksum=manifest.event_catalog_checksum,
                created_at=now,
                reason=reason,
                fence=0,
            )
            session.add(publication)
            session.flush()
            _write_publication_projection(session, publication, payload)
            for observation_id, slice_key in sorted(provenance.items()):
                session.add(
                    PublicationObservation(
                        publication_id=publication.publication_id,
                        observation_id=str(observation_id),
                        role="ledger_game",
                        slice_key=slice_key,
                        created_at=now,
                    )
                )
            self._invalidate_corrected_ledger_versions(
                session,
                stream_key=stream_key,
                season=season,
                corrected_provenance=corrected_provenance,
                keep_publication_id=publication.publication_id,
                now=now,
            )
            session.flush()
        return publication

    def get_historical_payload(self, publication_id: str) -> Any:
        """Read one inactive or superseded rehearsal payload by immutable ID."""

        with self.session() as session:
            publication = session.get(PublicationVersion, publication_id)
            if publication is None:
                raise ControlPlaneError("publication_not_found")
            if not publication_payload_matches_checksum(publication.payload, publication.checksum):
                raise ControlPlaneError("publication_checksum_mismatch")
            return json.loads(publication.payload)

    @staticmethod
    def _publication_provenance_matches(
        session: Session,
        publication_id: str,
        provenance: Mapping[str, str | None],
    ) -> bool:
        """Keep idempotency sensitive to source-only ledger corrections."""
        if not provenance:
            return False
        observed = set(
            session.scalars(
                select(PublicationObservation.observation_id).where(
                    PublicationObservation.publication_id == publication_id,
                    PublicationObservation.role.in_(("completeness_evidence", "ledger_game")),
                )
            )
        )
        if observed != set(provenance):
            return False
        rows = session.scalars(
            select(CollectionObservation).where(
                CollectionObservation.observation_id.in_(tuple(observed)),
            )
        ).all()
        for row in rows:
            try:
                scope = json.loads(row.scope)
            except (TypeError, ValueError):
                return False
            if not isinstance(scope, Mapping) or str(scope.get("game_id") or "") != str(
                provenance[row.observation_id] or ""
            ):
                return False
        return len(rows) == len(observed)

    @staticmethod
    def _assert_ledger_provenance(
        session: Session,
        *,
        season: str,
        cutoff: datetime,
        provenance: Mapping[str, str | None],
        manifest_id: str | None = None,
        sources_at: datetime | None = None,
    ) -> set[str]:
        """Validate exact accepted canonical-game evidence for a ledger write.

        Each game must be the ledger's current source.  With ``sources_at``, a
        game the ledger corrected after that instant is judged by the source
        it held then instead (``_ledger_sources_at``); every other check still
        applies to the evidence ``provenance`` names.
        """
        if not provenance:
            raise ControlPlaneError("ledger_provenance_required")
        # Only the evidence's identity is judged, never its payload.
        rows = session.execute(
            select(
                CollectionObservation.observation_id,
                CollectionObservation.manifest_id,
                CollectionObservation.provider,
                CollectionObservation.observation_type,
                CollectionObservation.scope,
                CollectionObservation.season,
                CollectionObservation.cutoff,
                CollectionObservation.schema_version,
                CollectionObservation.retrieved_at,
                CollectionObservation.accepted_at,
            ).where(
                CollectionObservation.observation_id.in_(tuple(provenance)),
            )
        ).all()
        if {row.observation_id for row in rows} != set(provenance):
            raise ControlPlaneError("ledger_provenance_not_accepted")
        # Each game's evidence is judged by the manifest that accepted it:
        # one of this season's ledger manifests, from this cutoff or an
        # earlier night, collected before that manifest's own deadline.
        manifest_keys = {row.manifest_id for row in rows}
        found = {
            manifest.manifest_id: manifest
            for manifest in session.scalars(
                select(CollectionManifest).where(
                    CollectionManifest.manifest_id.in_(tuple(key for key in manifest_keys if key))
                )
            )
        }
        manifests = {manifest_key: found.get(manifest_key) for manifest_key in manifest_keys}
        for manifest in manifests.values():
            if (
                manifest is None
                or manifest.season != season
                or _aware(manifest.cutoff) > _aware(cutoff)
                or "canonical_game_ledger" not in set(json.loads(manifest.scopes))
                or 1 not in set(json.loads(manifest.accepted_versions))
            ):
                raise ControlPlaneError("ledger_provenance_manifest_mismatch")
        for row in rows:
            manifest = manifests[row.manifest_id]
            try:
                scope = json.loads(row.scope)
            except (TypeError, ValueError) as error:
                raise ControlPlaneError("ledger_provenance_scope_mismatch") from error
            if (
                row.provider not in {"pbp", "nba_live_data", "pbp+nba_live_data"}
                or row.observation_type != "canonical_game_ledger"
                or row.season != season
                or _aware(row.cutoff) != _aware(manifest.cutoff)
                or _aware(row.retrieved_at) > _aware(manifest.collect_before)
                or _aware(row.accepted_at) > _aware(manifest.collect_before)
                or row.schema_version not in set(json.loads(manifest.accepted_versions))
                or not isinstance(scope, Mapping)
                or scope.get("surface") != "canonical_game_ledger"
                or str(scope.get("game_id") or "") != str(provenance[row.observation_id] or "")
            ):
                raise ControlPlaneError("ledger_provenance_scope_mismatch")
        composing = composing_ledger_manifest(session, season=season, cutoff=cutoff, manifest_id=manifest_id)
        expected_pairs = {
            (str(game_id), str(observation_id)) for observation_id, game_id in provenance.items()
        }
        game_ids = tuple(sorted({game_id for game_id, _ in expected_pairs}))
        # Each game with whether the ledger recorded its current source
        # observation as evidence of that game.
        evidenced = (
            select(LedgerObservationEvidence.game_id)
            .where(
                LedgerObservationEvidence.game_id == CanonicalGameLedgerGame.game_id,
                LedgerObservationEvidence.observation_id == CanonicalGameLedgerGame.source_observation_id,
            )
            .exists()
        )
        games = session.execute(
            select(
                CanonicalGameLedgerGame.game_id,
                CanonicalGameLedgerGame.source_observation_id,
                CanonicalGameLedgerGame.game_date,
                CanonicalGameLedgerGame.home_team_id,
                CanonicalGameLedgerGame.away_team_id,
                evidenced.label("evidenced"),
            ).where(CanonicalGameLedgerGame.game_id.in_(game_ids))
        ).all()
        current_pairs = {(str(game.game_id), str(game.source_observation_id)) for game in games}
        if sources_at is not None and current_pairs != expected_pairs:
            current_pairs = _ledger_sources_at(session, current_pairs - expected_pairs, sources_at) | (
                current_pairs & expected_pairs
            )
        if current_pairs != expected_pairs or not all(game.evidenced for game in games):
            raise ControlPlaneError("ledger_provenance_not_accepted")
        # Every game, whichever night accepted it, must be the game the
        # composing manifest's Event Catalog lists.  The catalog is held with
        # its payload, so the authority check verifies the very payload the
        # games are read from, downloaded once.
        catalog = (
            session.get(CatalogPublication, composing.event_catalog_publication_id)
            if composing.event_catalog_publication_id
            else None
        )
        try:
            resolve_publication_authority(
                session, season=season, cutoff=cutoff, manifest_id=composing.manifest_id
            )
        except PublicationGovernanceUnavailable as error:
            raise ControlPlaneError("event_catalog_required") from error
        governed = _catalog_game_identities(catalog.payload, cutoff)
        for game in games:
            if governed.get(str(game.game_id)) != (game.game_date, game.home_team_id, game.away_team_id):
                raise ControlPlaneError("ledger_provenance_catalog_mismatch")
        return {row.observation_id for row in rows}

    @staticmethod
    def _assert_completeness(
        session: Session,
        stream: PublicationStream,
        *,
        season: str,
        cutoff: datetime,
        manifest_id: str | None = None,
    ) -> set[str]:
        required = set(json.loads(stream.required_observations))
        observations = list(
            session.scalars(
                select(CollectionObservation).where(
                    CollectionObservation.season == season,
                    CollectionObservation.cutoff == cutoff,
                    CollectionObservation.manifest_id.is_not(None),
                )
            )
        )
        manifest_ids = {row.manifest_id for row in observations}
        if manifest_id is not None:
            observations = [row for row in observations if row.manifest_id == manifest_id]
            manifest_ids = {row.manifest_id for row in observations}
        elif len(manifest_ids) > 1:
            raise ControlPlaneError("mixed_manifest")
        matching_observations = [
            row
            for row in observations
            if row.provider == stream.provider and _observation_matches_scope(row, stream)
        ]
        observed = {row.observation_type for row in matching_observations}
        missing = sorted(required - observed)
        if missing:
            raise ControlPlaneError("incomplete_publication")
        provenance_ids: set[str] = {
            row.observation_id for row in matching_observations if row.observation_type in required
        }
        if stream.completeness_rule == "league_complete":
            team_ids: set[str] = set()
            team_codes: set[str] = set()
            invalid_team_evidence = False
            for observation in observations:
                if observation.provider != stream.provider or not _observation_matches_scope(
                    observation, stream
                ):
                    continue
                try:
                    evidence = json.loads(observation.payload)
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(evidence, Mapping):
                    continue
                if any(key in evidence for key in ("team_ids", "team_tricodes")):
                    invalid_team_evidence = True
                for team_evidence in _evidence_team_fields(evidence):
                    if any(key in team_evidence for key in ("team_ids", "team_tricodes")):
                        invalid_team_evidence = True
                    ids, ids_valid = _strict_team_ids(team_evidence.get("team_ids"))
                    codes, codes_valid = _strict_team_codes(
                        team_evidence.get("team_tricodes", team_evidence.get("teams"))
                    )
                    invalid_team_evidence |= not ids_valid or not codes_valid
                    team_ids.update(ids)
                    team_codes.update(codes)
                    if "team_id" in team_evidence:
                        team_id = str(team_evidence.get("team_id") or "")
                        if team_id not in NBA_TEAM_IDS:
                            invalid_team_evidence = True
                        else:
                            team_ids.add(team_id)
                    if "tricode" in team_evidence or "abbreviation" in team_evidence:
                        code = canonical_nba_team_abbreviation(
                            team_evidence.get("tricode", team_evidence.get("abbreviation"))
                        )
                        if code not in NBA_TEAM_TRICODES:
                            invalid_team_evidence = True
                        else:
                            team_codes.add(code)
                if observation.provider == stream.provider and _observation_matches_scope(
                    observation, stream
                ):
                    provenance_ids.add(observation.observation_id)
            if invalid_team_evidence:
                raise ControlPlaneError("league_incomplete")
            if team_ids and team_ids != NBA_TEAM_IDS:
                raise ControlPlaneError("league_incomplete")
            if not team_ids and team_codes != set(NBA_TEAM_TRICODES):
                raise ControlPlaneError("league_incomplete")
        if stream.completeness_rule == "base_complete" and required:
            expected_slices = STREAM_REQUIRED_SLICES.get(stream.stream_key)
            observed_slices: dict[str, set[str]] = {}
            accepted = False
            for observation in observations:
                if (
                    observation.provider != stream.provider
                    or not _observation_matches_scope(observation, stream)
                    or observation.observation_type not in required
                ):
                    continue
                try:
                    evidence = json.loads(observation.payload)
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(evidence, Mapping):
                    continue
                matching_bases = {
                    str(base)
                    for base in _evidence_bases(evidence)
                    if _registered_base_for_stream(stream.stream_key, base)
                }
                if not matching_bases:
                    continue
                accepted = True
                provenance_ids.add(observation.observation_id)
                if expected_slices is not None:
                    for base, slice_key in _evidence_slice_pairs(evidence):
                        if base in matching_bases and slice_key in expected_slices:
                            observed_slices.setdefault(slice_key, set()).add(observation.observation_id)
            if not accepted or (expected_slices is not None and set(observed_slices) != set(expected_slices)):
                raise ControlPlaneError("base_incomplete")
        if required and not provenance_ids:
            raise ControlPlaneError("incomplete_publication")
        return provenance_ids

    def compose_complete(
        self,
        stream_key: str,
        *,
        season: str,
        cutoff: datetime,
        payload: Any,
        expected_fence: int | None = None,
        manifest_id: str | None = None,
    ) -> PublicationVersion:
        return self.compose(
            stream_key,
            season=season,
            cutoff=cutoff,
            payload=payload,
            expected_fence=expected_fence,
            manifest_id=manifest_id,
        )

    def compose_from_observations(
        self,
        stream_key: str,
        *,
        season: str,
        cutoff: datetime,
        manifest_id: str,
        session: Session | None = None,
        composition_job_id: str | None = None,
    ) -> PublicationVersion:
        """Compose a governed NBA publication from its accepted evidence."""

        if stream_key not in (NBA_PUBLICATION_STREAM_KEYS | PLAYER_DIET_OBSERVATION_STREAM_KEYS):
            raise ControlPlaneError("stream_unsupported")
        with self._session_scope(session) as session:
            # A declared group owns its members' promotion.  Refusing here --
            # not only in the worker that skips grouped jobs -- keeps every
            # caller of the independent path from advancing half a group.
            if stream_key in repair_group_member_streams(session, manifest_id):
                raise ControlPlaneError("grouped_repair_pending")
            pointer_expectation = self._read_pointer_expectation(
                session,
                stream_key,
            )
            return self.compose(
                stream_key,
                season=season,
                cutoff=cutoff,
                payload=None,
                manifest_id=manifest_id,
                session=session,
                _pointer_expectation=pointer_expectation,
                _composition_job_id=composition_job_id,
            )

    def promote_repair_group(
        self,
        manifest_id: str,
        *,
        session: Session | None = None,
    ) -> RepairGroupPromotion:
        """Publish every member of one declared repair group, or nothing.

        The whole operation is one transaction.  Members are locked and
        guarded, then every replacement is composed and validated, and only
        then does any pointer move.  A failure at any point -- missing
        evidence, a stale guard, a validation or composition error, or a
        failure between two pointer updates -- leaves the complete prior
        publication state untouched.
        """

        now = self.clock()
        with self._session_scope(session) as session:
            found = _repair_group_rows(session, manifest_id)
            if found is None:
                raise ControlPlaneError("repair_group_not_found")
            group, members = found
            if group.promoted_at is not None:
                raise ControlPlaneError("repair_group_already_promoted")
            # The group row carries a foreign key to the manifest, so the
            # row always exists; what matters is that it is still the season's
            # authority.  A superseded manifest's catalog binding no longer
            # governs, so its declaration must not discard anything.
            manifest = session.get(CollectionManifest, manifest_id)
            if manifest.status != "active":
                raise ControlPlaneError("repair_group_manifest_inactive")
            cutoff = _aware(manifest.cutoff)

            # Phase 1 -- lock, guard, compose, and validate every member.
            # Members are ordered by stream key so concurrent operators take
            # the same locks in the same order.
            prepared: list[tuple[Any, _PublicationCandidate]] = []
            # Stream locks for every member first: the advance below locks a
            # stream after its pointer otherwise, the inverse of a prune.
            _lock_streams(session, (member.stream_key for member in members))
            for member in members:
                pointer = session.scalar(
                    select(PublicationPointer)
                    .where(PublicationPointer.stream_key == member.stream_key)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if (
                    pointer is None
                    or pointer.active_publication_id != member.expected_publication_id
                    or int(pointer.fence) != int(member.expected_fence)
                ):
                    raise ControlPlaneError("repair_group_guard_stale")
                prepared.append(
                    (
                        member,
                        self._prepare_publication_candidate(
                            session,
                            stream_key=member.stream_key,
                            season=group.season,
                            cutoff=cutoff,
                            payload=None,
                            manifest_id=manifest_id,
                        ),
                    )
                )

            # Phase 2 -- advance every pointer against the guard just proven.
            discarded: list[dict[str, Any]] = []
            published: list[dict[str, Any]] = []
            for member, candidate in prepared:
                displaced = session.get(
                    PublicationVersion,
                    member.expected_publication_id,
                )
                publication = self._compose_active_in_session(
                    session,
                    stream_key=member.stream_key,
                    season=group.season,
                    cutoff=cutoff,
                    encoded=candidate.encoded,
                    payload=candidate.payload,
                    expected_fence=int(member.expected_fence),
                    reason=group.reason,
                    provenance_ids=candidate.provenance_ids,
                    now=now,
                    authority=candidate.authority,
                    discard_rollback_target=True,
                )
                # The displaced version can predate this cutoff, so the
                # same-cutoff supersede inside the advance does not reach it.
                if displaced is not None:
                    displaced.status = "superseded"
                    discarded.append(
                        {
                            "stream_key": member.stream_key,
                            "publication_id": displaced.publication_id,
                            # The version's own fence, not the declared guard.
                            # The two agree here -- the guard just matched -- but
                            # the audit should name what it discarded, not what it
                            # was compared against.
                            "fence": int(displaced.fence),
                            "cutoff": _iso(displaced.cutoff),
                        }
                    )
                published.append(
                    {
                        "stream_key": member.stream_key,
                        "publication_id": publication.publication_id,
                        "fence": int(publication.fence),
                    }
                )

            # Settling the held jobs is load-bearing, not tidying.  Stamping
            # ``promoted_at`` below releases the group, so a member left
            # ``queued`` would be claimed by the very next worker pass and
            # composed again -- and that ordinary advance would set
            # ``previous_publication_id`` to the publication this repair just
            # made active, handing back the rollback target the repair exists
            # to destroy.
            session.execute(
                update(CompositionJob)
                .where(
                    CompositionJob.manifest_id == manifest_id,
                    CompositionJob.stream_key.in_([member.stream_key for member in members]),
                )
                .values(
                    status="succeeded",
                    updated_at=now,
                    claimed_generation=None,
                    last_error=None,
                )
            )
            group.promoted_at = now
            session.flush()
        return RepairGroupPromotion(
            group_id=group.group_id,
            manifest_id=manifest_id,
            reason=group.reason,
            discarded=tuple(discarded),
            published=tuple(published),
        )

    @staticmethod
    def _read_pointer_expectation(
        session: Session,
        stream_key: str,
    ) -> tuple[int, str | None]:
        """Capture concurrency identity without caching an ORM pointer row."""

        row = session.execute(
            select(
                PublicationPointer.fence,
                PublicationPointer.active_publication_id,
            ).where(PublicationPointer.stream_key == stream_key)
        ).one_or_none()
        return (int(row.fence), row.active_publication_id) if row is not None else (0, None)

    def cutover_season(
        self,
        season: str,
        *,
        actor: str,
        reason: str,
        dry_run: bool = False,
        expected_fences: Mapping[str, int] | None = None,
        leave_behind: Sequence[str] | None = None,
        session: Session | None = None,
    ) -> SeasonCutover:
        """Move the published season and every held stream to ``season`` at once.

        ``player_game_logs`` must have a held candidate of ``season``: it is
        what the product follows.  Every other enabled stream with a held
        candidate of ``season`` moves in the same transaction; a stream with
        none stays on its publication and adopts the season when its first
        candidate composes.  Every moved candidate must be intact, decodable,
        and bound to the same manifest and Event Catalog as the
        ``player_game_logs`` candidate, or nothing moves.  Stream rows, then
        pointers, are locked in key order, as every composition locks them,
        so a composition either finishes before the cutover reads or waits
        for it.  ``expected_fences`` (from a dry run) refuses with
        ``stale_composition`` when a moving pointer has advanced since.
        A dry run takes no lock and writes nothing.

        A stream other than ``player_game_logs`` whose candidate fails those
        checks is left behind on its current publication instead of blocking
        the cutover; a coupled family is left behind whole.  The dry run
        reports each one with its reason, and a real run must name exactly that
        set in ``leave_behind`` or refuses with ``cutover_leave_behind_mismatch``.
        """

        if not _valid_season(season):
            raise ControlPlaneError("invalid_season")
        if not dry_run and (not reason or len(reason.strip()) < 3):
            raise ControlPlaneError("reason_required")
        now = self.clock()
        with self._session_scope(session) as session:
            if not dry_run:
                _lock_streams(session, session.scalars(select(PublicationStream.stream_key)))
            streams = session.scalars(
                select(PublicationStream)
                .where(PublicationStream.enabled.is_(True))
                .order_by(PublicationStream.stream_key)
            ).all()
            rows: list[dict[str, Any]] = []
            moves = []
            pointers: dict[str, PublicationPointer | None] = {}
            for stream in streams:
                key = stream.stream_key
                pointer = session.get(PublicationPointer, key) if dry_run else _lock_pointer(session, key)
                pointers[key] = pointer
                current = (
                    session.get(PublicationVersion, pointer.active_publication_id)
                    if pointer is not None and pointer.active_publication_id
                    else None
                )
                candidate = None
                if current is not None and current.season != season:
                    candidate = session.scalars(
                        select(PublicationVersion)
                        .where(
                            PublicationVersion.stream_key == key,
                            PublicationVersion.season == season,
                            PublicationVersion.status == "candidate",
                        )
                        .order_by(
                            PublicationVersion.cutoff.desc(),
                            PublicationVersion.version.desc(),
                        )
                        .limit(1)
                    ).first()
                rows.append(
                    {
                        "stream_key": key,
                        "season": current.season if current is not None else None,
                        "publication_id": (current.publication_id if current is not None else None),
                        "fence": int(pointer.fence) if pointer is not None else 0,
                        "candidate_publication_id": (
                            candidate.publication_id if candidate is not None else None
                        ),
                        "candidate_cutoff": (
                            _iso(_aware(candidate.cutoff)) if candidate is not None else None
                        ),
                    }
                )
                if candidate is not None:
                    moves.append((key, stream, pointer, current, candidate))
            refusal, left_behind = self._cutover_refusal(
                session,
                moves,
                season=season,
                expected_fences=expected_fences,
            )
            if refusal is None and not dry_run and set(leave_behind or ()) != set(left_behind):
                refusal = "cutover_leave_behind_mismatch"
            for row in rows:
                if row["candidate_publication_id"] is None:
                    row["action"] = None
                elif row["stream_key"] in left_behind:
                    row["action"] = "leave_behind"
                else:
                    row["action"] = "move"
            moves = [move for move in moves if move[0] not in left_behind]
            left_rows = tuple(
                {"stream_key": key, "reason": reason} for key, reason in sorted(left_behind.items())
            )
            team_counts = self._season_team_completed_games(session, season)
            if dry_run:
                return SeasonCutover(
                    season=season,
                    dry_run=True,
                    refusal=refusal,
                    streams=tuple(rows),
                    team_completed_games=team_counts,
                    moved=(),
                    fences={},
                    left_behind=left_rows,
                )
            if refusal is not None:
                raise ControlPlaneError(refusal)
            moved = []
            for key, _stream, pointer, current, candidate in moves:
                from_previous = pointer.previous_publication_id
                _move_pointer_to_candidate(
                    session,
                    pointer,
                    candidate,
                    current=current,
                    actor=actor,
                    reason=reason,
                    now=now,
                )
                moved.append(
                    {
                        "stream_key": key,
                        "from_publication_id": current.publication_id,
                        "from_previous_publication_id": from_previous,
                        "from_season": current.season,
                        "to_publication_id": candidate.publication_id,
                        "fence": int(pointer.fence),
                    }
                )
            session.flush()
            return SeasonCutover(
                season=season,
                dry_run=False,
                refusal=None,
                streams=tuple(rows),
                team_completed_games=team_counts,
                moved=tuple(moved),
                fences={
                    key: int(pointer.fence) if pointer is not None else 0 for key, pointer in pointers.items()
                },
                left_behind=left_rows,
            )

    def _assert_candidate_ledger_lineage(
        self,
        session: Session,
        candidate: PublicationVersion,
    ) -> dict[str, str]:
        """Prove a ledger candidate's recorded games are accepted evidence.

        Returns ``{observation_id: game_id}`` after the same provenance check
        composition applies, bound to the candidate's own manifest.
        """

        provenance = self._candidate_ledger_lineage(session, candidate)
        self._assert_ledger_provenance(
            session,
            season=candidate.season,
            cutoff=_aware(candidate.cutoff),
            provenance=provenance,
            manifest_id=candidate.manifest_id,
        )
        return provenance

    @staticmethod
    def _candidate_ledger_lineage(session: Session, candidate: PublicationVersion) -> dict[str, str]:
        """A ledger candidate's recorded ``{observation_id: game_id}``."""

        provenance = PublicationService._candidate_ledger_lineages(session, [candidate.publication_id])[
            candidate.publication_id
        ]
        if provenance is None:
            raise ControlPlaneError("ledger_provenance_not_accepted")
        return provenance

    @staticmethod
    def _candidate_ledger_lineages(
        session: Session, publication_ids: Sequence[str]
    ) -> dict[str, dict[str, str] | None]:
        """Each ledger candidate's recorded ``{observation_id: game_id}``, by publication ID.

        ``None`` for a candidate that recorded a game without its game ID.
        """

        lineages: dict[str, dict[str, str] | None] = {
            publication_id: {} for publication_id in publication_ids
        }
        lineage_rows = session.execute(
            select(
                PublicationObservation.publication_id,
                PublicationObservation.observation_id,
                PublicationObservation.slice_key,
                CollectionObservation.scope,
            )
            .join(
                CollectionObservation,
                CollectionObservation.observation_id == PublicationObservation.observation_id,
            )
            .where(
                PublicationObservation.publication_id.in_(tuple(lineages)),
                PublicationObservation.role.in_(
                    (
                        "completeness_evidence",
                        "ledger_game",
                    )
                ),
            )
        ).all()
        for publication_id, observation_id, slice_key, scope_json in lineage_rows:
            provenance = lineages[str(publication_id)]
            if provenance is None:
                continue
            scope = _safe_json_mapping(scope_json)
            game_id = str(slice_key or scope.get("game_id") or "")
            if not game_id:
                lineages[str(publication_id)] = None
                continue
            provenance[str(observation_id)] = game_id
        return lineages

    def _cutover_refusal(
        self,
        session: Session,
        moves,
        *,
        season: str,
        expected_fences: Mapping[str, int] | None,
    ) -> tuple[str | None, dict[str, str]]:
        """The reason a cutover with these moves must refuse, or ``None``,
        and the streams it would leave behind with their reasons.

        Every moved candidate must be complete and bound: a verified manifest
        and Event Catalog identity shared with the ``player_game_logs``
        candidate, and a payload and lineage that cover exactly the governed
        games of that authority (all thirty teams) -- the same checks
        composition and operator activation apply.  A failure in any other
        stream leaves that stream behind (and the rest of its coupled family)
        rather than refusing; one in ``player_game_logs`` always refuses.
        """

        by_stream = {key: (stream, candidate) for key, stream, _p, _c, candidate in moves}
        if PUBLISHED_SEASON_STREAM not in by_stream:
            return "cutover_player_game_logs_candidate_required", {}
        if expected_fences is not None and any(
            expected_fences.get(key) is None or int(expected_fences[key]) != int(pointer.fence)
            for key, _stream, pointer, _current, _candidate in moves
        ):
            return "stale_composition", {}
        authority = None
        left_behind: dict[str, str] = {}
        for key in [PUBLISHED_SEASON_STREAM, *sorted(set(by_stream) - {PUBLISHED_SEASON_STREAM})]:
            stream, candidate = by_stream[key]
            refusal = self.season_candidate_refusal(
                session, stream, candidate, season=season, authority=authority
            )
            if refusal is not None:
                if key == PUBLISHED_SEASON_STREAM:
                    return refusal, {}
                left_behind[key] = refusal
                continue
            if authority is None:
                authority = (
                    candidate.manifest_id,
                    candidate.event_catalog_publication_id,
                    candidate.event_catalog_checksum,
                )
        return None, coupled_left_behind(by_stream, left_behind)

    def season_candidate_refusal(
        self,
        session: Session,
        stream: PublicationStream,
        candidate: PublicationVersion,
        *,
        season: str,
        authority: tuple[str, str, str] | None = None,
        ledger_lineage: bool = True,
        readiness_rule: bool = True,
    ) -> str | None:
        """Why a cutover to ``season`` would leave ``candidate`` behind, or ``None``.

        Its family's Readiness Rule at the candidate's own cutoff and
        authority, then every per-publication check of ``_assert_cutover_candidate``.
        ``authority`` adds the cutover's cross-stream rule (the
        ``player_game_logs`` candidate's manifest and Event Catalog); without
        it the candidate is judged on its own, as an Unpublished Season read
        judges it (crf04/statsplus#330).  Without ``ledger_lineage`` the
        verdict leaves out ``season_candidate_lineage_refusals``, the one check
        a later ledger correction can change, so it holds for the publication.
        Without ``readiness_rule`` it leaves out the Readiness Rule: a reader
        who selects the season judges its sample (crf04/statsplus#386).
        """

        if readiness_rule and not self._readiness_rule_holds(
            stream.stream_key,
            season=season,
            cutoff=_aware(candidate.cutoff),
            authority=candidate if candidate.manifest_id else None,
        ):
            return NOT_READY_REASON
        try:
            self._assert_cutover_candidate(
                session, stream, candidate, season=season, authority=authority, ledger_lineage=ledger_lineage
            )
        except ControlPlaneError as error:
            return error.reason
        return None

    def season_candidate_lineage_refusals(
        self,
        session: Session,
        candidates: Sequence[tuple[PublicationStream, PublicationVersion]],
        *,
        as_created: bool = False,
    ) -> dict[str, str | None]:
        """Why each ledger candidate's games are no longer the ledger's accepted evidence, by publication ID.

        The ledger replaces a corrected game's source observation in place, so
        this can refuse a candidate whose other checks passed.  With
        ``as_created`` a game corrected after the candidate was created is
        judged by the source the ledger held at its ``created_at``: the
        Unpublished Season read keeps serving it until the next candidate
        records the correction (crf04/statsplus#528).  Candidates that record
        the same games under the same manifest and cutoff (and, with
        ``as_created``, creation time) share one verdict, judged once.
        """

        refusals: dict[str, str | None] = {
            candidate.publication_id: None for _stream, candidate in candidates
        }
        ledger = [candidate for stream, candidate in candidates if stream.provider == "ledger"]
        lineages = self._candidate_ledger_lineages(
            session, [candidate.publication_id for candidate in ledger]
        )
        verdicts: dict[
            tuple[str, datetime, str | None, frozenset[tuple[str, str]], datetime | None], str | None
        ] = {}
        for candidate in ledger:
            provenance = lineages[candidate.publication_id]
            if provenance is None:
                refusals[candidate.publication_id] = "ledger_provenance_not_accepted"
                continue
            sources_at = _aware(candidate.created_at) if as_created else None
            lineage = (
                candidate.season,
                _aware(candidate.cutoff),
                candidate.manifest_id,
                frozenset(provenance.items()),
                sources_at,
            )
            if lineage not in verdicts:
                try:
                    self._assert_ledger_provenance(
                        session,
                        season=candidate.season,
                        cutoff=_aware(candidate.cutoff),
                        provenance=provenance,
                        manifest_id=candidate.manifest_id,
                        sources_at=sources_at,
                    )
                except ControlPlaneError as error:
                    verdicts[lineage] = error.reason
                else:
                    verdicts[lineage] = None
            refusals[candidate.publication_id] = verdicts[lineage]
        return refusals

    def _assert_cutover_candidate(
        self,
        session: Session,
        stream: PublicationStream,
        candidate: PublicationVersion,
        *,
        season: str,
        authority: tuple[str, str, str] | None,
        ledger_lineage: bool = True,
    ) -> None:
        key = stream.stream_key
        if not publication_payload_matches_checksum(
            candidate.payload,
            candidate.checksum,
        ):
            raise ControlPlaneError("publication_checksum_mismatch")
        try:
            verified = verify_publication_authority(session, candidate)
        except PublicationGovernanceUnavailable as error:
            raise ControlPlaneError("publication_governance_unavailable") from error
        identity = (
            verified.manifest_id,
            verified.event_catalog_publication_id,
            verified.event_catalog_checksum,
        )
        if authority is not None and identity != authority:
            raise ControlPlaneError("cutover_authority_mismatch")
        if self.l15_expectation_resolver is None:
            raise ControlPlaneError("publication_governance_unavailable")
        try:
            expected = resolve_governed_team_game_ids(
                self.l15_expectation_resolver,
                candidate.season,
                _aware(candidate.cutoff),
                window="l15" if key.endswith("_l15") else "season",
                manifest_id=verified.manifest_id,
                event_catalog_publication_id=verified.event_catalog_publication_id,
                event_catalog_checksum=verified.event_catalog_checksum,
            )
        except PublicationGovernanceUnavailable as error:
            # Also refuses an authority that does not govern all thirty teams.
            raise ControlPlaneError("publication_governance_unavailable") from error
        governed = {str(game_id) for game_ids in expected.values() for game_id in game_ids}
        if stream.provider == "ledger":
            lineage = (
                self._assert_candidate_ledger_lineage(session, candidate)
                if ledger_lineage
                else self._candidate_ledger_lineage(session, candidate)
            )
            if set(lineage.values()) != governed:
                raise ControlPlaneError("publication_game_set_mismatch")
        _validate_activation_candidate_payload(
            key,
            candidate.payload,
            season=season,
            expected_game_ids_by_team=expected,
        )
        if key == PUBLISHED_SEASON_STREAM:
            from app.services.database_first_activation import (
                decode_player_game_logs,
            )

            rows = decode_player_game_logs(
                json.loads(candidate.payload),
                season=season,
            )
            # Every governed game, with rows for both of its teams: the
            # participants the governed per-team expectation names.
            participants = {
                game_id: {
                    str(team_id)
                    for team_id, game_ids in expected.items()
                    if game_id in {str(value) for value in game_ids}
                }
                for game_id in governed
            }
            covered: dict[str, set[str]] = {}
            for row in rows:
                covered.setdefault(str(row.game_id), set()).add(str(row.team_id))
            if covered != participants:
                raise ControlPlaneError("publication_game_set_mismatch")

    @staticmethod
    def _season_team_completed_games(
        session: Session,
        season: str,
    ) -> tuple[dict[str, Any], ...]:
        """Completed Regular Season games per team in the canonical ledger."""

        counts: dict[int, list[Any]] = {}
        for row in session.execute(
            select(
                CanonicalGameLedgerGame.home_team_id,
                CanonicalGameLedgerGame.home_team_tricode,
                CanonicalGameLedgerGame.away_team_id,
                CanonicalGameLedgerGame.away_team_tricode,
            ).where(
                CanonicalGameLedgerGame.season == season,
                CanonicalGameLedgerGame.season_type == "Regular Season",
            )
        ):
            for team_id, tricode in (
                (row.home_team_id, row.home_team_tricode),
                (row.away_team_id, row.away_team_tricode),
            ):
                entry = counts.setdefault(int(team_id), [tricode, 0])
                entry[1] += 1
        return tuple(
            {"team_id": team_id, "tricode": tricode, "completed_games": games}
            for team_id, (tricode, games) in sorted(counts.items())
        )

    def revert_season_cutover(
        self,
        cutover: Mapping[str, Any],
        *,
        reason: str,
        session: Session | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Undo one cutover: every moved stream returns to its exact prior state.

        ``cutover`` is the cutover's audit record.  The revert is refused with
        ``cutover_superseded`` once any stream that was enabled at the cutover
        has moved since, so it can never undo later work.  Each moved pointer
        names its pre-cutover active and previous publications again.  The
        candidate the cutover promoted is withdrawn: superseded, and its
        pointer-history row revoked, so the reverted season keeps no retained
        authority and its payload is no longer kept by retention.
        """

        moved = list(cutover.get("moved") or ())
        fences = dict(cutover.get("fences") or {})
        if not moved:
            raise ControlPlaneError("cutover_not_found")
        now = self.clock()
        with self._session_scope(session) as session:
            _lock_streams(session, session.scalars(select(PublicationStream.stream_key)))
            for key in sorted(fences):
                pointer = _lock_pointer(session, key)
                fence = int(pointer.fence) if pointer is not None else 0
                if fence != int(fences[key]):
                    raise ControlPlaneError("cutover_superseded")
            plans = []
            for item in moved:
                pointer = session.get(PublicationPointer, item["stream_key"])
                promoted = session.get(PublicationVersion, item["to_publication_id"])
                if (
                    pointer is None
                    or pointer.active_publication_id != item["to_publication_id"]
                    or pointer.previous_publication_id != item["from_publication_id"]
                    or promoted is None
                ):
                    raise ControlPlaneError("cutover_superseded")
                # Every restoration target must still exist intact before any
                # pointer is written; a missing one refuses the whole revert.
                restored = session.get(PublicationVersion, item["from_publication_id"])
                previous_id = item.get("from_previous_publication_id")
                previous = session.get(PublicationVersion, previous_id) if previous_id else None
                if any(
                    target is None
                    or target.stream_key != item["stream_key"]
                    or not publication_payload_matches_checksum(target.payload, target.checksum)
                    for target in ((restored, previous) if previous_id else (restored,))
                ):
                    raise ControlPlaneError("cutover_restore_unavailable")
                plans.append((item, pointer, promoted, restored))
            for item, pointer, promoted, restored in plans:
                pointer.fence = int(pointer.fence) + 1
                pointer.active_publication_id = restored.publication_id
                pointer.previous_publication_id = item.get("from_previous_publication_id")
                pointer.updated_at = now
                restored.status = "active"
                promoted.status = "superseded"
                _revoke_pointer_history(
                    session,
                    pointer.stream_key,
                    (promoted.publication_id,),
                    now=now,
                    fence=pointer.fence,
                )
                _record_pointer_activation(session, pointer, restored, now=now)
            session.flush()
            return tuple(
                {
                    "stream_key": pointer.stream_key,
                    "publication_id": restored.publication_id,
                    "season": restored.season,
                    "fence": int(pointer.fence),
                }
                for _item, pointer, _promoted, restored in plans
            )

    def current(self, stream_key: str) -> PublicationVersion | None:
        with self.session() as session:
            pointer = session.get(PublicationPointer, stream_key)
            return (
                session.get(PublicationVersion, pointer.active_publication_id)
                if pointer and pointer.active_publication_id
                else None
            )

    def rollback(
        self,
        stream_key: str,
        *,
        reason: str,
        expected_fence: int | None = None,
        session: Session | None = None,
    ) -> PublicationVersion:
        if not reason or len(reason.strip()) < 3:
            raise ControlPlaneError("reason_required")
        if any(stream_key in family for family in COUPLED_PUBLICATION_STREAM_FAMILIES):
            # Moving one window of a coupled family back would leave the
            # product observing two generations of one fact.  Recovery for
            # these streams goes through the family rollback, which moves
            # every window or none.
            raise ControlPlaneError("publication_family_coupled")
        now = self.clock()
        with self._session_scope(session) as session:
            pointer = session.scalar(
                select(PublicationPointer)
                .where(PublicationPointer.stream_key == stream_key)
                .with_for_update()
            )
            if pointer is None or not pointer.previous_publication_id:
                raise ControlPlaneError("rollback_unavailable")
            if expected_fence is not None and pointer.fence != expected_fence:
                raise ControlPlaneError("stale_composition")
            prior = session.get(PublicationVersion, pointer.previous_publication_id)
            current = session.get(PublicationVersion, pointer.active_publication_id)
            if prior is None or current is None:
                raise ControlPlaneError("rollback_unavailable")
            _assert_rollback_target_not_revoked(session, stream_key, prior)
            if not publication_payload_matches_checksum(prior.payload, prior.checksum):
                raise ControlPlaneError("publication_checksum_mismatch")
            if stream_key in NBA_PUBLICATION_STREAM_KEYS:
                try:
                    verify_publication_authority(session, prior)
                except PublicationGovernanceUnavailable as error:
                    raise ControlPlaneError("publication_governance_unavailable") from error
            pointer.fence += 1
            version = PublicationVersion(
                publication_id=_uuid(),
                stream_key=stream_key,
                season=prior.season,
                cutoff=prior.cutoff,
                version=current.version + 1,
                status="rollback",
                checksum=prior.checksum,
                payload=prior.payload,
                manifest_id=prior.manifest_id,
                event_catalog_publication_id=prior.event_catalog_publication_id,
                event_catalog_checksum=prior.event_catalog_checksum,
                created_at=now,
                reason=reason.strip()[:255],
                fence=pointer.fence,
            )
            session.add(version)
            session.flush()
            _write_publication_projection(session, version, prior.payload)
            source_refs = session.scalars(
                select(PublicationObservation).where(
                    PublicationObservation.publication_id == prior.publication_id,
                )
            ).all()
            for source_ref in source_refs:
                session.add(
                    PublicationObservation(
                        publication_id=version.publication_id,
                        observation_id=source_ref.observation_id,
                        role=source_ref.role,
                        slice_key=source_ref.slice_key,
                        created_at=now,
                    )
                )
            current.status = "superseded"
            prior.status = "superseded"
            pointer.previous_publication_id, pointer.active_publication_id, pointer.updated_at = (
                current.publication_id,
                version.publication_id,
                now,
            )
            _record_rollback_history(
                session,
                pointer,
                version,
                withdrawn=current,
                source=prior,
                now=now,
            )
        return version

    def promote_publication_family(
        self,
        promotions: Sequence[FamilyPromotion],
        *,
        actor: str,
        reason: str,
        validate_payload: Callable[[str, str], None] | None = None,
        validate_family: Callable[[Session, Sequence[tuple[str, PublicationVersion]]], None] | None = None,
        session: Session | None = None,
    ) -> tuple[PublicationVersion, ...]:
        """Move several coupled pointers to staged candidates, or move none.

        Some publication families are read as a set: the product must never
        observe one window in one rendered format while its sibling is in
        another.  Their pointers therefore advance in one short transaction
        that locks every pointer, revalidates every expected identity, fence,
        authority triple, checksum, and candidate payload, and only then
        mutates.  A single failure leaves the whole family on its current
        pair, which stays served throughout.

        ``validate_payload`` is the family's own last-moment check on the
        exact bytes about to become active.  The control plane deliberately
        does not know what makes one family's payload acceptable.
        """

        if not promotions:
            raise ControlPlaneError("stream_unsupported")
        if not reason or len(reason.strip()) < 3:
            raise ControlPlaneError("reason_required")
        # Deterministic lock order: two concurrent family operations can then
        # only ever queue behind each other, never deadlock against each other.
        ordered = tuple(sorted(promotions, key=lambda item: item.stream_key))
        if len({item.stream_key for item in ordered}) != len(ordered):
            raise ControlPlaneError("duplicate_publication_stream")
        now = self.clock()
        with self._session_scope(session) as session:
            pointers: dict[str, PublicationPointer] = {}
            candidates: dict[str, PublicationVersion] = {}
            currents: dict[str, PublicationVersion] = {}
            for item in ordered:
                pointer = session.scalar(
                    select(PublicationPointer)
                    .where(PublicationPointer.stream_key == item.stream_key)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if (
                    pointer is None
                    or pointer.active_publication_id != item.expected_publication_id
                    or int(pointer.fence) != int(item.expected_fence)
                ):
                    raise ControlPlaneError("stale_composition")
                current = session.get(PublicationVersion, pointer.active_publication_id)
                candidate = session.get(PublicationVersion, item.candidate_publication_id)
                if (
                    current is None
                    or candidate is None
                    or candidate.stream_key != item.stream_key
                    or candidate.status != "candidate"
                ):
                    raise ControlPlaneError("publication_candidate_invalid")
                if candidate.season != current.season or _aware(candidate.cutoff) != _aware(current.cutoff):
                    raise ControlPlaneError("publication_candidate_invalid")
                # A candidate may not rest on weaker authority than the row it
                # replaces.  A ledger-composed active version records no
                # authority on the row -- it carries it through its accepted
                # observations -- so an unbound active constrains nothing and
                # the candidate's own binding is strictly stronger.  Where the
                # active row is bound, the candidate must match it exactly.
                if current.manifest_id is not None and (
                    candidate.manifest_id != current.manifest_id
                    or candidate.event_catalog_publication_id != current.event_catalog_publication_id
                    or candidate.event_catalog_checksum != current.event_catalog_checksum
                ):
                    raise ControlPlaneError("ledger_provenance_manifest_mismatch")
                if not publication_payload_matches_checksum(candidate.payload, candidate.checksum):
                    raise ControlPlaneError("publication_checksum_mismatch")
                if validate_payload is not None:
                    validate_payload(item.stream_key, candidate.payload)
                pointers[item.stream_key] = pointer
                candidates[item.stream_key] = candidate
                currents[item.stream_key] = current
            if validate_family is not None:
                # The family proves the candidates are one coherent generation
                # before any pointer moves.  Per-window checks alone would
                # accept two windows that never existed together.
                validate_family(
                    session, tuple((item.stream_key, candidates[item.stream_key]) for item in ordered)
                )
            promoted = []
            for item in ordered:
                candidate = candidates[item.stream_key]
                _move_pointer_to_candidate(
                    session,
                    pointers[item.stream_key],
                    candidate,
                    current=currents[item.stream_key],
                    actor=actor,
                    reason=reason,
                    now=now,
                )
                promoted.append(candidate)
            session.flush()
        return tuple(promoted)

    def rollback_publication_family(
        self,
        stream_keys: Sequence[str],
        *,
        reason: str,
        expected_fences: Mapping[str, int] | None = None,
        validate_payload: Callable[[str, str], None] | None = None,
        validate_family: Callable[[Session, Sequence[tuple[str, PublicationVersion]]], None] | None = None,
        session: Session | None = None,
    ) -> tuple[PublicationVersion, ...]:
        """Roll a coupled family back together, or roll none of it back.

        Recovery has to preserve the invariant promotion established: the two
        windows are one product fact.  ``validate_payload`` lets the owning
        family refuse a target its deployed code can no longer read, so an
        administrative action cannot knowingly create an outage.

        After a season cutover a family can be split: a window with no
        candidate of the new season stays on the old one.  Only the windows
        on the newest season moved most recently, so only they roll back; the
        others stay where they are and still take part in ``validate_family``
        as the target they keep.
        """

        ordered = tuple(sorted(set(stream_keys)))
        if not ordered:
            raise ControlPlaneError("stream_unsupported")
        if not reason or len(reason.strip()) < 3:
            raise ControlPlaneError("reason_required")
        now = self.clock()
        rolled_back = []
        with self._session_scope(session) as session:
            locked = []
            for stream_key in ordered:
                pointer = session.scalar(
                    select(PublicationPointer)
                    .where(PublicationPointer.stream_key == stream_key)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if pointer is None or not pointer.active_publication_id:
                    raise ControlPlaneError("rollback_unavailable")
                if expected_fences is not None:
                    expected = expected_fences.get(stream_key)
                    if expected is None or int(pointer.fence) != int(expected):
                        raise ControlPlaneError("stale_composition")
                current = session.get(PublicationVersion, pointer.active_publication_id)
                if current is None:
                    raise ControlPlaneError("rollback_unavailable")
                locked.append((stream_key, pointer, current))
            newest = max(current.season for _key, _pointer, current in locked)
            plans = []
            staying = []
            for stream_key, pointer, current in locked:
                if current.season != newest:
                    staying.append((stream_key, current))
                    continue
                if not pointer.previous_publication_id:
                    raise ControlPlaneError("rollback_unavailable")
                prior = session.get(PublicationVersion, pointer.previous_publication_id)
                if prior is None:
                    raise ControlPlaneError("rollback_unavailable")
                _assert_rollback_target_not_revoked(session, stream_key, prior)
                if not publication_payload_matches_checksum(prior.payload, prior.checksum):
                    raise ControlPlaneError("publication_checksum_mismatch")
                if validate_payload is not None:
                    validate_payload(stream_key, prior.payload)
                plans.append((stream_key, pointer, prior, current))
            if validate_family is not None:
                # The target pair has to be a pair that could have existed
                # together, or recovery would create the very mixed-format
                # family that atomic promotion exists to prevent.
                validate_family(
                    session,
                    tuple(
                        sorted(
                            [(stream_key, prior) for stream_key, _p, prior, _c in plans] + staying,
                            key=lambda target: target[0],
                        )
                    ),
                )
            for stream_key, pointer, prior, current in plans:
                pointer.fence = int(pointer.fence) + 1
                version = PublicationVersion(
                    publication_id=_uuid(),
                    stream_key=stream_key,
                    season=prior.season,
                    cutoff=prior.cutoff,
                    version=current.version + 1,
                    status="rollback",
                    checksum=prior.checksum,
                    payload=prior.payload,
                    manifest_id=prior.manifest_id,
                    event_catalog_publication_id=(prior.event_catalog_publication_id),
                    event_catalog_checksum=prior.event_catalog_checksum,
                    created_at=now,
                    reason=reason.strip()[:255],
                    fence=int(pointer.fence),
                )
                session.add(version)
                session.flush()
                _write_publication_projection(session, version, prior.payload)
                for source_ref in session.scalars(
                    select(PublicationObservation).where(
                        PublicationObservation.publication_id == prior.publication_id,
                    )
                ).all():
                    session.add(
                        PublicationObservation(
                            publication_id=version.publication_id,
                            observation_id=source_ref.observation_id,
                            role=source_ref.role,
                            slice_key=source_ref.slice_key,
                            created_at=now,
                        )
                    )
                current.status = "superseded"
                prior.status = "superseded"
                pointer.previous_publication_id = current.publication_id
                pointer.active_publication_id = version.publication_id
                pointer.updated_at = now
                _record_rollback_history(
                    session,
                    pointer,
                    version,
                    withdrawn=current,
                    source=prior,
                    now=now,
                )
                rolled_back.append(version)
            session.flush()
        return tuple(rolled_back)

    def prune_history(
        self, *, stream_key: str | None = None, season: str | None = None, session: Session | None = None
    ) -> PruneResult:
        """Delete rendered facts for every publication that can no longer serve.

        A publication keeps its payload and projection only while it is the
        pointer's active or previous (rollback target) publication, a candidate
        awaiting activation, the latest eligible (activated, unrevoked,
        unretired) version of its season, or a superseded version of a season
        after the stream's active one that was never withdrawn
        (``publication_withdrawn``), which an Unpublished Season read of a
        past game may still serve: every such version cut in the last
        ``AS_OF_DAILY_RETENTION_DAYS`` days, and before that the newest
        version of its stream and season in each week (``_retention_week``).
        The keep set is computed per stream across all seasons even when
        ``season`` narrows what may be deleted.
        A history row whose publication is already gone never shadows an older
        row that still exists.  The stream row, then the pointer, are locked first
        in the order every writer uses, so a concurrent rollback finishes before
        the keep set is read (or waits for this prune) and its target cannot be
        deleted from under it.  Every pointer-creating writer holds the stream
        lock, so a first composition cannot interleave either; a stream with no
        pointer yet keeps only its candidates.
        History rows and raw collection observations are never deleted; the
        normalized ``PublicationObservation`` lineage goes with its publication.
        """

        deleted = 0
        kept = {reason: 0 for reason in PRUNE_KEEP_REASONS}
        with self._session_scope(session) as session:
            # Stream rows first (a first composition creates the pointer under
            # the stream lock), then the pointers, as every writer orders them.
            stream_query = (
                select(PublicationStream.stream_key).order_by(PublicationStream.stream_key).with_for_update()
            )
            pointer_query = (
                select(PublicationPointer)
                .order_by(PublicationPointer.stream_key)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if stream_key is not None:
                stream_query = stream_query.where(PublicationStream.stream_key == stream_key)
                pointer_query = pointer_query.where(PublicationPointer.stream_key == stream_key)
            locked_streams = sorted(session.scalars(stream_query))
            pointers = {pointer.stream_key: pointer for pointer in session.scalars(pointer_query)}
            history = PublicationPointerHistory
            newer = aliased(PublicationPointerHistory)
            eligible = (
                history.revoked_at.is_(None),
                history.retired_at.is_(None),
            )
            season_latest: dict[str, set[str]] = {}
            for stream, publication_id in session.execute(
                select(history.stream_key, history.publication_id).where(
                    *eligible,
                    ~select(newer.history_id)
                    .where(
                        newer.stream_key == history.stream_key,
                        newer.season == history.season,
                        newer.fence > history.fence,
                        newer.revoked_at.is_(None),
                        newer.retired_at.is_(None),
                        select(PublicationVersion.publication_id)
                        .where(PublicationVersion.publication_id == newer.publication_id)
                        .exists(),
                    )
                    .exists(),
                )
            ):
                season_latest.setdefault(stream, set()).add(publication_id)
            active_seasons = dict(
                session.execute(
                    select(PublicationVersion.stream_key, PublicationVersion.season).where(
                        PublicationVersion.publication_id.in_(
                            sorted(
                                pointer.active_publication_id
                                for pointer in pointers.values()
                                if pointer.active_publication_id
                            )
                        )
                    )
                ).all()
            )
            version_query = select(
                PublicationVersion.publication_id,
                PublicationVersion.stream_key,
                PublicationVersion.status,
                PublicationVersion.season,
                PublicationVersion.cutoff,
                PublicationVersion.version,
                publication_withdrawn(PublicationVersion.publication_id),
            ).where(PublicationVersion.stream_key.in_(locked_streams))
            if season is not None:
                version_query = version_query.where(PublicationVersion.season == season)
            restore_targets = _reversible_cutover_targets(session)
            versions = session.execute(version_query).all()
            horizon = _aware(self.clock()) - timedelta(days=AS_OF_DAILY_RETENTION_DAYS)
            # The newest servable version of each held stream, season and week.
            week_newest: dict[tuple[str, str, tuple[int, int]], tuple[tuple[datetime, int], str]] = {}
            for publication_id, stream, status, version_season, cutoff, version, withdrawn in versions:
                if (
                    stream in active_seasons
                    and version_season > active_seasons[stream]
                    and (status == "candidate" or (status == "superseded" and not withdrawn))
                ):
                    week = (stream, version_season, _retention_week(cutoff))
                    rank = (_aware(cutoff), int(version))
                    if week not in week_newest or rank > week_newest[week][0]:
                        week_newest[week] = (rank, publication_id)
            weekly = {publication_id for _rank, publication_id in week_newest.values()}
            doomed: list[str] = []
            for publication_id, stream, status, version_season, cutoff, _version, withdrawn in versions:
                pointer = pointers.get(stream)
                if pointer is not None and pointer.active_publication_id == publication_id:
                    reason = "active"
                elif pointer is not None and pointer.previous_publication_id == publication_id:
                    reason = "previous"
                elif status == "candidate":
                    reason = "candidate"
                elif publication_id in season_latest.get(stream, ()):
                    reason = "season_latest"
                elif publication_id in restore_targets:
                    reason = "cutover_restore"
                elif (
                    status == "superseded"
                    and not withdrawn
                    and stream in active_seasons
                    and version_season > active_seasons[stream]
                    and (_aware(cutoff) >= horizon or publication_id in weekly)
                ):
                    reason = "as_of"
                else:
                    doomed.append(publication_id)
                    continue
                kept[reason] += 1
            for row in (
                session.scalars(
                    select(PublicationVersion).where(PublicationVersion.publication_id.in_(doomed))
                )
                if doomed
                else ()
            ):
                session.delete(row)
                deleted += 1
        return PruneResult(deleted=deleted, kept=kept)


class CollectionOperationsService(_SessionService):
    """Bounded operational evidence, retention, and completeness gates."""

    def __init__(
        self,
        engine: Engine,
        *,
        publication_service: PublicationService | None = None,
        collection_control: CollectionControlService | None = None,
        collector_tokens: CollectorTokenService | None = None,
        alert_adapter: EmailAlertAdapter | None = None,
        l15_expectation_resolver=None,
        projection_collection: Any | None = None,
        publication_rebuilds: Mapping[str, Any] | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        super().__init__(engine, clock=clock)
        self.publication_service = publication_service
        self.collection_control = collection_control
        self.collector_tokens = collector_tokens
        self.alert_adapter = alert_adapter or EmailAlertAdapter()
        self.l15_expectation_resolver = l15_expectation_resolver
        self.projection_collection = projection_collection
        # One durable rebuild service per publication family that has one.
        self.publication_rebuilds = dict(publication_rebuilds or {})

    def set_projection_collection(self, coordinator: Any | None) -> None:
        """Attach the scheduled projection coordinator after graph assembly."""

        self.projection_collection = coordinator

    @staticmethod
    def _validate_reason(actor: str, action: str, resource: str, reason: str) -> tuple[str, str, str, str]:
        values = (str(actor).strip(), str(action).strip(), str(resource).strip(), str(reason).strip())
        if not values[0] or not values[1] or not values[2] or len(values[3]) < 3:
            raise ControlPlaneError("reason_required")
        return values[0][:128], values[1][:64], values[2][:128], values[3][:255]

    def _run_operator(
        self,
        *,
        actor: str,
        action: str,
        resource: str,
        reason: str,
        mutation: Callable[[Session], Any],
        details: Mapping[str, Any] = (),
        details_from_result: Callable[[Any], Mapping[str, Any]] | None = None,
    ) -> OperatorActionResult:
        """Run state change, audit, and durable job in one DB transaction.

        ``details_from_result`` lets an action whose evidence is only known
        under the transaction -- such as the exact publications a repair
        discarded -- record it in the same single audit event.
        """

        actor, action, resource, reason = self._validate_reason(actor, action, resource, reason)
        now = self.clock()
        with self.session() as session, session.begin():
            job = OperatorJob(
                job_id=_uuid(),
                actor=actor,
                action=action,
                resource=resource,
                reason=reason,
                status="running",
                created_at=now,
            )
            session.add(job)
            session.flush()
            changed = mutation(session)
            job.status = "succeeded"
            job.completed_at = self.clock()
            resolved = dict(details)
            if details_from_result is not None:
                resolved.update(details_from_result(changed))
            audit = AuditEvent(
                event_id=_uuid(),
                actor=actor,
                action=action,
                resource=resource,
                reason=reason,
                details=_json({**resolved, "operator_job_id": job.job_id}),
                created_at=now,
            )
            session.add(audit)
        return OperatorActionResult(changed, job, audit)

    def activate_season(
        self, season: str, *, actor: str, reason: str, cutoff: datetime | None = None
    ) -> OperatorActionResult:
        if self.collection_control is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="season.activate",
            resource=season,
            reason=reason,
            mutation=lambda session: self.collection_control.activate_season(
                season, actor=actor, cutoff=cutoff, session=session
            ),
        )

    def rollback_publication(
        self, stream_key: str, *, actor: str, reason: str, expected_fence: int | None = None
    ) -> OperatorActionResult:
        if self.publication_service is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="publication.rollback",
            resource=stream_key,
            reason=reason,
            mutation=lambda session: self.publication_service.rollback(
                stream_key, reason=reason, expected_fence=expected_fence, session=session
            ),
        )

    def start_publication_rebuild(
        self,
        family: str,
        *,
        actor: str,
        reason: str,
        expected,
        season: str | None = None,
        cutoff: datetime | None = None,
    ) -> OperatorActionResult:
        """Start one durable publication-format rebuild for a family."""

        service = self._rebuild_service(family)
        return self._run_operator(
            actor=actor,
            action="publication.rebuild",
            resource=family,
            reason=reason,
            mutation=lambda session: service.start(
                actor=actor,
                reason=reason,
                expected=expected,
                season=season,
                cutoff=cutoff,
                session=session,
            ),
        )

    def rollback_publication_family(self, family: str, *, actor: str, reason: str) -> OperatorActionResult:
        """Roll one publication family back atomically."""

        service = self._rebuild_service(family)
        return self._run_operator(
            actor=actor,
            action="publication.family_rollback",
            resource=family,
            reason=reason,
            mutation=lambda session: service.rollback(actor=actor, reason=reason, session=session),
        )

    def publication_rebuild_status(self, family: str, rebuild_id: str) -> dict:
        """Return one rebuild's bounded operator view."""

        return self._rebuild_service(family).status(rebuild_id)

    def _rebuild_service(self, family: str):
        service = (self.publication_rebuilds or {}).get(family)
        if service is None:
            raise ControlPlaneError("stream_unsupported")
        return service

    def activate_stream(
        self,
        stream_key: str,
        *,
        actor: str,
        reason: str,
        season: str | None = None,
        cutoff: datetime | None = None,
        parity_artifact_id: str | None = None,
        candidate_publication_id: str | None = None,
        expected_traditional_publication_id: str | None = None,
    ) -> OperatorActionResult:
        if self.publication_service is None:
            raise ControlPlaneError("control_plane_unavailable")
        if (
            _requires_team_window_expectation(stream_key)
            and candidate_publication_id is not None
            and (season is None or cutoff is None)
        ):
            raise ControlPlaneError("publication_governance_unavailable")
        return self._run_operator(
            actor=actor,
            action="stream.activate",
            resource=stream_key,
            reason=reason,
            mutation=lambda session: self.publication_service.activate_stream(
                stream_key,
                reason=reason,
                season=season,
                cutoff=cutoff,
                parity_artifact_id=parity_artifact_id,
                candidate_publication_id=candidate_publication_id,
                expected_traditional_publication_id=(expected_traditional_publication_id),
                actor=actor,
                require_candidate=not self._enables_first_collection(session, stream_key),
                session=session,
            ),
        )

    @staticmethod
    def _enables_first_collection(session: Session, stream_key: str) -> bool:
        """Is this the operator enabling an NBA stream for its first collection?

        NBA-owned snapshot streams are registered disabled, and ingestion only
        accepts observations for an enabled stream, so their first candidate
        cannot exist before the enable.  Once the stream is bound to a
        publication that cycle is over and the candidate gate applies again.
        Ledger streams never take this path: their evidence arrives on a
        separate observation stream, so the parity gates stay unchanged.
        """

        row = session.get(PublicationStream, stream_key)
        if row is None or row.provider != "nba":
            return False
        if row.publication_strategy != "snapshot_replace":
            return False
        pointer = session.get(PublicationPointer, stream_key)
        return pointer is None or not pointer.active_publication_id

    def cutover_season(
        self,
        season: str,
        *,
        actor: str,
        reason: str,
        dry_run: bool = False,
        expected_fences: Mapping[str, int] | None = None,
        leave_behind: Sequence[str] | None = None,
    ) -> OperatorActionResult | SeasonCutover:
        """Run (or, with ``dry_run``, only plan) one audited season cutover."""

        if self.publication_service is None:
            raise ControlPlaneError("control_plane_unavailable")
        if dry_run:
            return self.publication_service.cutover_season(
                season,
                actor=actor,
                reason=reason,
                dry_run=True,
                expected_fences=expected_fences,
                leave_behind=leave_behind,
            )
        return self._run_operator(
            actor=actor,
            action="season.cutover",
            resource=season,
            reason=reason,
            mutation=lambda session: self.publication_service.cutover_season(
                season,
                actor=actor,
                reason=reason,
                expected_fences=expected_fences,
                leave_behind=leave_behind,
                session=session,
            ),
            details_from_result=lambda cutover: cutover.audit_details,
        )

    def revert_season_cutover(
        self,
        season: str,
        cutover_id: str,
        *,
        actor: str,
        reason: str,
    ) -> OperatorActionResult:
        """Undo one cutover, named by its operator job id, in one transaction."""

        if self.publication_service is None:
            raise ControlPlaneError("control_plane_unavailable")

        def revert(session: Session):
            return self.publication_service.revert_season_cutover(
                self._cutover_record(session, season, cutover_id),
                reason=reason,
                session=session,
            )

        return self._run_operator(
            actor=actor,
            action="season.cutover_revert",
            resource=season,
            reason=reason,
            mutation=revert,
            details={"cutover_id": cutover_id},
            details_from_result=lambda restored: {
                "restored": [dict(item) for item in restored],
            },
        )

    @staticmethod
    def _cutover_record(
        session: Session,
        season: str,
        cutover_id: str,
    ) -> Mapping[str, Any]:
        for details in session.scalars(
            select(AuditEvent.details).where(
                AuditEvent.action == "season.cutover",
                AuditEvent.resource == season,
            )
        ):
            record = _safe_json_mapping(details)
            if record.get("operator_job_id") == cutover_id:
                return record
        raise ControlPlaneError("cutover_not_found")

    def retry_composition(self, job_id: str, *, actor: str, reason: str) -> OperatorActionResult:
        if self.publication_service is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="composition.retry",
            resource=job_id,
            reason=reason,
            mutation=lambda session: self.publication_service.retry(job_id, reason=reason, session=session),
        )

    def start_cycle(self, manifest_id: str, *, actor: str, reason: str) -> OperatorActionResult:
        if self.collection_control is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="cycle.start",
            resource=manifest_id,
            reason=reason,
            mutation=lambda session: self.collection_control.open_cycle(manifest_id, session=session),
        )

    def promote_repair_group(self, manifest_id: str, *, actor: str, reason: str) -> OperatorActionResult:
        """Publish one declared repair group as a single audited change."""

        if self.publication_service is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="publication.repair_group.promote",
            resource=manifest_id,
            reason=reason,
            mutation=lambda session: self.publication_service.promote_repair_group(
                manifest_id, session=session
            ),
            details_from_result=lambda promotion: promotion.audit_details,
        )

    def scoped_repair(
        self, stream_key: str, *, season: str, cutoff: datetime, actor: str, reason: str
    ) -> OperatorActionResult:
        if self.publication_service is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="scoped_repair.start",
            resource=stream_key,
            reason=reason,
            details={"stream_key": stream_key},
            mutation=lambda session: self.publication_service.enqueue(
                stream_key, season=season, cutoff=cutoff, session=session
            ),
        )

    def finish_cycle(self, cycle_id: str, *, status: str, actor: str, reason: str) -> OperatorActionResult:
        if self.collection_control is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="cycle.finish",
            resource=cycle_id,
            reason=reason,
            mutation=lambda session: self.collection_control.finish_cycle(
                cycle_id, status=status, reason=reason, session=session
            ),
        )

    def govern_not_applicable(
        self, cycle_id: str, stream_key: str, *, actor: str, reason: str
    ) -> OperatorActionResult:
        if self.collection_control is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="cycle.not_applicable",
            resource=cycle_id,
            reason=reason,
            details={"stream_key": stream_key},
            mutation=lambda session: self.collection_control.govern_not_applicable(
                cycle_id, stream_key, actor=actor, reason=reason, session=session
            ),
        )

    def bootstrap(
        self, season: str, catalog_type: str, *, cutoff: datetime, actor: str, reason: str
    ) -> OperatorActionResult:
        if self.collection_control is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="bootstrap.start",
            resource=f"{season}:{catalog_type}",
            reason=reason,
            mutation=lambda session: self.collection_control.create_bootstrap_request(
                season, catalog_type, cutoff=cutoff, session=session
            ),
        )

    def revoke_collector(self, identity_id: str, *, actor: str, reason: str) -> OperatorActionResult:
        if self.collector_tokens is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="collector.revoke",
            resource=identity_id,
            reason=reason,
            mutation=lambda session: self.collector_tokens.revoke(identity_id, session=session),
        )

    def rotate_collector(
        self, identity_id: str, *, actor: str, reason: str, overlap_seconds: int = 3600
    ) -> OperatorActionResult:
        if self.collector_tokens is None:
            raise ControlPlaneError("control_plane_unavailable")
        return self._run_operator(
            actor=actor,
            action="collector.rotate",
            resource=identity_id,
            reason=reason,
            mutation=lambda session: self.collector_tokens.rotate(
                identity_id, overlap_seconds=overlap_seconds, session=session
            ),
        )

    def audit(
        self, *, actor: str, action: str, resource: str, reason: str, details: Mapping[str, Any] = ()
    ) -> AuditEvent:
        return self._run_operator(
            actor=actor,
            action=action,
            resource=resource,
            reason=reason,
            mutation=lambda _session: None,
            details=details,
        ).audit

    def reconciliation(
        self, *, season: str, kind: str, reason: str, details: Mapping[str, Any] = ()
    ) -> ReconciliationItem:
        if not _valid_season(season) or not kind or not reason:
            raise ControlPlaneError("invalid_reconciliation")
        row = ReconciliationItem(
            item_id=_uuid(),
            season=season,
            kind=kind[:64],
            reason=reason[:64],
            details=_json(dict(details)),
            created_at=self.clock(),
        )
        with self.session() as session, session.begin():
            session.add(row)
        return row

    def resolve_reconciliation(self, item_id: str, *, actor: str, reason: str) -> OperatorActionResult:
        def resolve(session: Session) -> ReconciliationItem:
            item = session.get(ReconciliationItem, item_id)
            if item is None:
                raise ControlPlaneError("reconciliation_not_found")
            if item.status != "open":
                raise ControlPlaneError("reconciliation_already_resolved")
            item.status, item.resolved_at = "resolved", self.clock()
            return item

        return self._run_operator(
            actor=actor,
            action="reconciliation.resolve",
            resource=item_id,
            reason=reason,
            mutation=resolve,
        )

    def alert(self, *, cycle_id: str | None, severity: str, code: str) -> CollectionAlert:
        if severity not in {"warning", "critical"} or not code:
            raise ControlPlaneError("invalid_alert")
        row = CollectionAlert(
            alert_id=_uuid(), cycle_id=cycle_id, severity=severity, code=code[:64], created_at=self.clock()
        )
        with self.session() as session, session.begin():
            session.add(row)
            _add_audit(
                session,
                actor="system",
                action="alert.open",
                resource=cycle_id or "collection",
                reason=code,
                details={"cycle_id": cycle_id, "severity": severity, "code": code[:64]},
                created_at=row.created_at,
            )
            # The durable alert and its external notification are one service
            # operation: a failed adapter must roll back the alert row so the
            # scheduler can retry without inventing an acknowledged alert.
            self.alert_adapter.send(code=code, severity=severity, cycle_id=cycle_id)
        return row

    def _open_lifecycle_alert(
        self,
        session: Session,
        *,
        cycle_id: str,
        severity: str,
        code: str,
        now: datetime,
    ) -> bool:
        existing = session.scalar(
            select(CollectionAlert).where(
                CollectionAlert.cycle_id == cycle_id,
                CollectionAlert.code == code,
                CollectionAlert.status == "open",
            )
        )
        if existing is not None:
            return False
        row = CollectionAlert(
            alert_id=_uuid(),
            cycle_id=cycle_id,
            severity=severity,
            code=code[:64],
            status="open",
            created_at=now,
        )
        session.add(row)
        _add_audit(
            session,
            actor="system",
            action="alert.open",
            resource=cycle_id,
            reason=code,
            details={"cycle_id": cycle_id, "severity": severity, "code": code[:64]},
            created_at=now,
        )
        session.flush()
        _add_notification_intent(session, alert=row, now=now)
        return True

    def _recover_lifecycle_alerts(self, session: Session, *, cycle_id: str, now: datetime) -> bool:
        open_alerts = list(
            session.scalars(
                select(CollectionAlert).where(
                    CollectionAlert.cycle_id == cycle_id,
                    CollectionAlert.status == "open",
                    CollectionAlert.code.in_(("first_failure", "stale_threshold", "cycle_attention")),
                )
            )
        )
        if not open_alerts:
            return False
        for alert in open_alerts:
            alert.status, alert.resolved_at = "resolved", now
        prior_recovery = session.scalar(
            select(CollectionAlert).where(
                CollectionAlert.cycle_id == cycle_id,
                CollectionAlert.code == "recovery",
            )
        )
        if prior_recovery is not None:
            return True
        recovery = CollectionAlert(
            alert_id=_uuid(),
            cycle_id=cycle_id,
            severity="warning",
            code="recovery",
            status="resolved",
            created_at=now,
            resolved_at=now,
        )
        session.add(recovery)
        _add_audit(
            session,
            actor="system",
            action="alert.recovered",
            resource=cycle_id,
            reason="collection_recovered",
            details={"cycle_id": cycle_id},
            created_at=now,
        )
        session.flush()
        _add_notification_intent(session, alert=recovery, now=now)
        return True

    def evaluate_cycle_alerts(
        self, *, cycle_id: str | None = None, now: datetime | None = None
    ) -> dict[str, int]:
        """Re-evaluate cycles and open or resolve their lifecycle alerts.

        This is the per-cycle half of ``run_maintenance``: it never reconciles,
        deletes observations or prunes history, so an operator can re-run it
        without those side effects.  Alerts are keyed by cycle and code, so
        repeating it opens no duplicate alert and no second recovery.
        """

        current = _aware(now or self.clock())
        attention = 0
        evaluated = 0
        completed = 0
        control = self.collection_control or CollectionControlService(self.engine, clock=self.clock)
        evaluated_cycle_ids: list[str] = []
        with self.session() as session, session.begin():
            query = select(CollectionCycle).where(CollectionCycle.status.in_(LIFECYCLE_EVALUATED_STATUSES))
            if cycle_id is not None:
                if session.get(CollectionCycle, cycle_id) is None:
                    raise ControlPlaneError("cycle_not_found")
                query = query.where(CollectionCycle.cycle_id == cycle_id)
            cycles = session.scalars(query.order_by(CollectionCycle.cycle_id)).all()
            for cycle in cycles:
                evaluated += 1
                evaluated_cycle_ids.append(cycle.cycle_id)
                manifest = session.get(CollectionManifest, cycle.manifest_id)
                missing = _cycle_missing_streams(session, self.engine, cycle, manifest)
                session.add(
                    ValidationSummary(
                        summary_id=_uuid(),
                        cycle_id=cycle.cycle_id,
                        status="attention" if missing else "passed",
                        counts=_json({"missing_streams": missing}),
                        created_at=current,
                    )
                )
                age = (current - _aware(cycle.created_at)).total_seconds()
                jobs = session.scalars(
                    select(CompositionJob).where(
                        CompositionJob.season == cycle.season,
                        CompositionJob.cutoff == cycle.cutoff,
                        CompositionJob.manifest_id == cycle.manifest_id,
                    )
                ).all()
                work_pending = any(job.status in {"queued", "running"} for job in jobs)
                actual_failure = cycle.status == "failed" or any(job.status == "failed" for job in jobs)
                if not missing and not work_pending and not actual_failure:
                    self._recover_lifecycle_alerts(session, cycle_id=cycle.cycle_id, now=current)
                    # Nothing is owed any more: finish the cycle through the
                    # same validated transition an operator uses (status,
                    # completed_at and attention_reason only).  The row is
                    # locked and reloaded first, so a cycle superseded by
                    # another session since it was read is left alone instead
                    # of being overwritten with ``complete``.
                    current_row = _lock_cycle(session, cycle.cycle_id)
                    if current_row is not None and current_row.status == "attention":
                        control.finish_cycle(cycle.cycle_id, status="complete", session=session)
                        completed += 1
                elif not work_pending:
                    if actual_failure:
                        self._open_lifecycle_alert(
                            session,
                            cycle_id=cycle.cycle_id,
                            severity="critical",
                            code="first_failure",
                            now=current,
                        )
                    elif age >= STALE_ALERT_SECONDS:
                        self._open_lifecycle_alert(
                            session,
                            cycle_id=cycle.cycle_id,
                            severity="warning",
                            code="stale_threshold",
                            now=current,
                        )
                if missing and not work_pending and age >= ATTENTION_ALERT_SECONDS:
                    # Only a collecting cycle moves to attention; a failed or
                    # complete one keeps its status and only alerts.  The row
                    # is locked and reloaded first, so a cycle superseded by
                    # another session since it was read is left alone.
                    current_row = _lock_cycle(session, cycle.cycle_id)
                    if current_row is not None and current_row.status == "collecting":
                        control.finish_cycle(
                            cycle.cycle_id,
                            status="attention",
                            reason="cycle_window_expired",
                            session=session,
                        )
                    if (
                        current_row is not None
                        and current_row.status in LIFECYCLE_EVALUATED_STATUSES
                        and self._open_lifecycle_alert(
                            session,
                            cycle_id=cycle.cycle_id,
                            severity="critical",
                            code="cycle_attention",
                            now=current,
                        )
                    ):
                        attention += 1
        # Notifications leave only after the alert rows are durable, so a
        # failing adapter can neither roll them back nor make a rerun resend
        # an alert that already went out.
        self._deliver_alert_notifications(evaluated_cycle_ids, now=current)
        return {"cycles_evaluated": evaluated, "cycles_attention": attention, "cycles_completed": completed}

    def _deliver_alert_notifications(self, cycle_ids: list[str], *, now: datetime) -> None:
        """Send every owed notification for these cycles exactly once, barring a crash.

        An alert is owed a send while it has an ``alert.notify_pending`` event
        and no ``alert.notified`` event.  Each is claimed with a row lock
        (``FOR UPDATE SKIP LOCKED``) inside a short transaction, so overlapping
        runs cannot both deliver it; the ``notified`` event is re-checked under
        the lock and committed with it.  The send happens inside that
        transaction: if the process dies between the send and the commit, the
        alert is sent again on the next run.  Delivery is at least once, never
        lost.  A failed send leaves the alert pending for the next run, and the
        first error is raised after every owed alert was attempted.
        """

        if not cycle_ids:
            return
        with self.session() as session:
            notified = select(AuditEvent.resource).where(AuditEvent.action == "alert.notified")
            owed = list(
                session.scalars(
                    select(CollectionAlert.alert_id)
                    .where(
                        CollectionAlert.cycle_id.in_(cycle_ids),
                        CollectionAlert.alert_id.in_(
                            select(AuditEvent.resource).where(AuditEvent.action == "alert.notify_pending")
                        ),
                        CollectionAlert.alert_id.not_in(notified),
                    )
                    .order_by(CollectionAlert.created_at, CollectionAlert.code)
                )
            )
        first_error: Exception | None = None
        for alert_id in owed:
            with self.session() as session, session.begin():
                alert = session.scalar(
                    select(CollectionAlert)
                    .where(CollectionAlert.alert_id == alert_id)
                    .with_for_update(skip_locked=True)
                )
                if alert is None:
                    continue  # another run holds the claim
                if session.scalar(
                    select(AuditEvent.event_id)
                    .where(AuditEvent.action == "alert.notified", AuditEvent.resource == alert_id)
                    .limit(1)
                ):
                    continue
                if alert.status != "open" and alert.code != "recovery":
                    continue  # resolved before it was ever announced
                try:
                    self.alert_adapter.send(code=alert.code, severity=alert.severity, cycle_id=alert.cycle_id)
                except Exception as error:
                    first_error = first_error or error
                    continue
                _add_audit(
                    session,
                    actor="system",
                    action="alert.notified",
                    resource=alert_id,
                    reason=alert.code,
                    details={"cycle_id": alert.cycle_id, "code": alert.code},
                    created_at=now,
                )
        if first_error is not None:
            raise first_error

    def run_maintenance(
        self, *, season: str, cutoff: datetime, now: datetime | None = None
    ) -> dict[str, Any]:
        """Run deterministic reconciliation, GC, validation and stale alerts."""
        current = _aware(now or self.clock())
        enqueued = (
            self.publication_service.reconcile_pending(season=season, cutoff=cutoff)
            if self.publication_service
            else 0
        )
        deleted = self.gc_observations(now=current)
        pruned = (
            self.publication_service.prune_history(season=season)
            if self.publication_service is not None
            else None
        )
        publications_pruned = pruned.deleted if pruned is not None else 0
        publications_kept = dict(pruned.kept) if pruned is not None else {}
        attention = self.evaluate_cycle_alerts(now=current)["cycles_attention"]
        return {
            "jobs_enqueued": enqueued,
            "observations_deleted": deleted,
            "publications_pruned": publications_pruned,
            "publications_kept": publications_kept,
            "cycles_attention": attention,
        }

    def record_usage(
        self,
        collector_id: str,
        *,
        envelopes: int = 0,
        bytes_received: int = 0,
        polls: int = 0,
        max_polls: int = USAGE_MAX_POLLS,
        max_envelopes: int = USAGE_MAX_ENVELOPES,
        max_bytes: int = USAGE_MAX_BYTES,
    ) -> CollectorUsage:
        if (
            min(envelopes, bytes_received, polls) < 0
            or polls > max_polls
            or envelopes > max_envelopes
            or bytes_received > max_bytes
        ):
            raise ControlPlaneError("usage_limit")
        now = self.clock()
        with self.session() as session, session.begin():
            row = session.scalar(
                select(CollectorUsage).where(CollectorUsage.collector_id == collector_id).with_for_update()
            )
            if row is None:
                try:
                    with session.begin_nested():
                        row = CollectorUsage(collector_id=collector_id, window_started_at=now)
                        session.add(row)
                        session.flush()
                except IntegrityError:
                    row = session.scalar(
                        select(CollectorUsage)
                        .where(CollectorUsage.collector_id == collector_id)
                        .with_for_update()
                    )
            if row is None:
                raise ControlPlaneError("usage_unavailable")
            if (_aware(now) - _aware(row.window_started_at)).total_seconds() >= USAGE_WINDOW_SECONDS:
                # Keep the locked primary-key row in place.  Replacing it
                # creates an identity collision and can leave stale counters
                # visible to another worker between the two writes.
                row.window_started_at = now
                row.poll_count = 0
                row.envelope_count = 0
                row.byte_count = 0
            row.poll_count = int(row.poll_count or 0)
            row.envelope_count = int(row.envelope_count or 0)
            row.byte_count = int(row.byte_count or 0)
            if (
                row.poll_count + polls > max_polls
                or row.envelope_count + envelopes > max_envelopes
                or row.byte_count + bytes_received > max_bytes
            ):
                raise ControlPlaneError("usage_limit")
            row.envelope_count += envelopes
            row.byte_count += bytes_received
            row.poll_count += polls
        return row

    def list_reconciliation(self, *, limit: int = 50) -> list[ReconciliationItem]:
        bounded_limit = max(1, min(int(limit), 100))
        with self.session() as session:
            return list(
                session.scalars(
                    select(ReconciliationItem)
                    .where(ReconciliationItem.status == "open")
                    .order_by(ReconciliationItem.created_at.desc())
                    .limit(bounded_limit)
                )
            )

    def diagnostics(self, *, limit: int = 50) -> dict[str, Any]:
        bounded = max(1, min(int(limit), 100))
        now = _aware(self.clock())
        with self.session() as session:

            def rows(model):
                return list(session.scalars(select(model).order_by(model.created_at.desc()).limit(bounded)))

            cycles = rows(CollectionCycle)
            streams = list(
                session.scalars(
                    select(PublicationStream).order_by(PublicationStream.stream_key.asc()).limit(bounded)
                )
            )
            alerts = rows(CollectionAlert)
            items = rows(ReconciliationItem)
            validations = rows(ValidationSummary)
            jobs = rows(OperatorJob)
            usage = list(
                session.scalars(
                    select(CollectorUsage).order_by(CollectorUsage.collector_id.asc()).limit(bounded)
                )
            )
            collectors = list(
                session.scalars(
                    select(CollectorIdentity).order_by(CollectorIdentity.identity_id.asc()).limit(bounded)
                )
            )
            pointers = {
                row.stream_key: row
                for row in session.scalars(
                    select(PublicationPointer).where(
                        PublicationPointer.stream_key.in_([stream.stream_key for stream in streams])
                    )
                )
            }
            active_ids = [row.active_publication_id for row in pointers.values() if row.active_publication_id]
            publications = {
                row.publication_id: row
                for row in session.scalars(
                    select(PublicationVersion).where(PublicationVersion.publication_id.in_(active_ids))
                )
            }
            leases = {
                row.collector_id: row
                for row in session.scalars(
                    select(CollectorLease).where(
                        CollectorLease.collector_id.in_([row.collector_id for row in usage])
                    )
                )
            }

        def stream_diagnostic(row: PublicationStream) -> dict[str, Any]:
            available = row.publication_strategy != "never_schedule"
            pointer = pointers.get(row.stream_key)
            publication = publications.get(pointer.active_publication_id) if pointer else None
            age_seconds: int | None = None
            if not available:
                freshness_status = "unavailable"
            elif publication is None:
                freshness_status = "missing"
            else:
                raw_age = max(0, math.floor((now - _aware(publication.created_at)).total_seconds()))
                age_seconds = min(raw_age, MAX_DIAGNOSTIC_AGE_SECONDS)
                threshold = FRESHNESS_RULE_SECONDS.get(row.freshness_rule)
                freshness_status = "fresh" if threshold is not None and raw_age <= threshold else "stale"
            activation_status = "unavailable" if not available else "active" if row.enabled else "inactive"
            return {
                "stream_key": row.stream_key,
                "provider": row.provider,
                "owner": row.owner,
                "enabled": bool(row.enabled),
                "available": available,
                "activation_status": activation_status,
                "freshness_rule": row.freshness_rule,
                "publication_id": publication.publication_id if publication else None,
                "coverage_cutoff": _iso(publication.cutoff) if publication else None,
                "fence": min(MAX_DIAGNOSTIC_AGE_SECONDS, max(0, int(pointer.fence))) if pointer else None,
                "freshness_status": freshness_status,
                "age_seconds": age_seconds,
            }

        def usage_diagnostic(row: CollectorUsage) -> dict[str, Any]:
            reset_at = _aware(row.window_started_at) + timedelta(seconds=USAGE_WINDOW_SECONDS)
            retry_after = min(
                MAX_DIAGNOSTIC_AGE_SECONDS,
                max(0, math.ceil((reset_at - now).total_seconds())),
            )
            lease = leases.get(row.collector_id)
            lease_active = lease is not None and _aware(lease.lease_expires_at) > now
            concurrency_retry = (
                min(
                    MAX_DIAGNOSTIC_AGE_SECONDS,
                    max(0, math.ceil((_aware(lease.lease_expires_at) - now).total_seconds())),
                )
                if lease_active
                else 0
            )
            return {
                "collector_id": row.collector_id,
                "poll_count": min(MAX_DIAGNOSTIC_AGE_SECONDS, max(0, int(row.poll_count or 0))),
                "envelope_count": min(MAX_DIAGNOSTIC_AGE_SECONDS, max(0, int(row.envelope_count or 0))),
                "byte_count": min(MAX_DIAGNOSTIC_AGE_SECONDS, max(0, int(row.byte_count or 0))),
                "concurrency_count": 1 if lease_active else 0,
                "limits": {
                    "poll_count": USAGE_MAX_POLLS,
                    "envelope_count": USAGE_MAX_ENVELOPES,
                    "byte_count": USAGE_MAX_BYTES,
                    "concurrency_count": USAGE_MAX_CONCURRENCY,
                },
                "window_started_at": _iso(row.window_started_at),
                "window_resets_at": _iso(reset_at),
                "retry_after_seconds": retry_after,
                "concurrency_retry_after_seconds": concurrency_retry,
            }

        diagnostics = {
            "cycles": [
                {
                    "cycle_id": row.cycle_id,
                    "season": row.season,
                    "status": row.status,
                    "cutoff": row.cutoff.isoformat(),
                }
                for row in cycles
            ],
            "streams": [stream_diagnostic(row) for row in streams],
            "collectors": [
                {
                    "identity_id": row.identity_id,
                    "environment": row.environment,
                    "revoked": row.revoked_at is not None,
                    "last_seen_at": _iso(row.last_seen_at),
                    "release_version": row.release_version,
                    "release_checksum": row.release_checksum,
                }
                for row in collectors
            ],
            "alerts": [
                {"alert_id": row.alert_id, "severity": row.severity, "code": row.code, "status": row.status}
                for row in alerts
            ],
            "reconciliation": [reconciliation_item_view(row) for row in items],
            "validation": [
                {"summary_id": row.summary_id, "cycle_id": row.cycle_id, "status": row.status}
                for row in validations
            ],
            "usage": [usage_diagnostic(row) for row in usage],
            "jobs": [
                {
                    "job_id": row.job_id,
                    "action": row.action,
                    "resource": row.resource,
                    "status": row.status,
                    "created_at": row.created_at.isoformat(),
                    "completed_at": _iso(row.completed_at),
                    "error_code": row.error_code,
                }
                for row in jobs
            ],
        }
        if self.projection_collection is not None:
            diagnostics["projections"] = self.projection_collection.diagnostics(limit=bounded)
        return diagnostics

    def validate_completeness(self, *, cycle_id: str) -> dict[str, Any]:
        """Derive a validation summary from accepted evidence and governance.

        Caller-supplied team/base lists and boolean ``complete`` flags are
        deliberately not accepted: they were an unsafe bypass around the
        persisted stream gates.
        """
        with self.session() as session:
            cycle = session.get(CollectionCycle, cycle_id)
            if cycle is None:
                raise ControlPlaneError("cycle_not_found")
            governed = set(
                session.scalars(
                    select(GovernedNotApplicable.stream_key).where(GovernedNotApplicable.cycle_id == cycle_id)
                )
            )
            manifest = session.get(CollectionManifest, cycle.manifest_id)
            missing = _cycle_missing_streams(session, self.engine, cycle, manifest)
            return {
                "complete": not missing,
                "missing_streams": missing,
                "governed_not_applicable": sorted(governed),
            }

    def store_validation(self, cycle_id: str, *, status: str, counts: Mapping[str, Any]) -> ValidationSummary:
        if status not in {"passed", "failed", "attention"}:
            raise ControlPlaneError("invalid_validation_status")
        row = ValidationSummary(
            summary_id=_uuid(),
            cycle_id=cycle_id,
            status=status,
            counts=_json(dict(counts)),
            created_at=self.clock(),
        )
        with self.session() as session, session.begin():
            session.add(row)
        return row

    def gc_observations(
        self, *, now: datetime | None = None, retention_days: int = OBSERVATION_RETENTION_DAYS
    ) -> int:
        if retention_days < 1:
            raise ControlPlaneError("invalid_retention")
        cutoff = _aware(now or self.clock()) - timedelta(days=retention_days)
        with self.session() as session, session.begin():
            # Retention joins exact normalized provenance rows.  It never
            # searches arbitrary rendered publication JSON for identifiers.
            # Every publication prune_history keeps (held candidates carrying
            # an older manifest's rows included) still needs its evidence;
            # a pruned publication's links cascade away with it, so its
            # observations age out here.
            protected = set(session.scalars(select(PublicationObservation.observation_id)))
            # Canonical-ledger evidence is governed and retained indefinitely
            # (#25): every observation that has ever supplied an accepted game
            # -- including superseded correction observations -- is referenced
            # durably by the ledger observation-evidence table and is exempt
            # from the generic retention window regardless of age.  The join is
            # on the exact durable reference, never on rendered JSON.
            protected |= set(session.scalars(select(LedgerObservationEvidence.observation_id)))
            rows = session.scalars(
                select(CollectionObservation).where(CollectionObservation.accepted_at < cutoff)
            ).all()
            rows = [row for row in rows if row.observation_id not in protected]
            count = len(rows)
            for row in rows:
                session.delete(row)
        return count


def _add_notification_intent(session: Session, *, alert: CollectionAlert, now: datetime) -> None:
    """Record, in the transaction that creates a lifecycle alert, that it is owed a send.

    The intent is durable: delivery works from these events, so a crash after
    commit cannot lose a notification, and alerts created before this event
    existed (already announced by an older run) have none and are never sent.
    """

    _add_audit(
        session,
        actor="system",
        action="alert.notify_pending",
        resource=alert.alert_id,
        reason=alert.code,
        details={"cycle_id": alert.cycle_id, "code": alert.code},
        created_at=now,
    )


class EmailAlertAdapter:
    """Pluggable bounded alert sink; production supplies the email transport."""

    def __init__(self, sender: Callable[[str, str], None] | None = None) -> None:
        self.sender = sender

    def send(self, *, code: str, severity: str, cycle_id: str | None = None) -> None:
        if severity not in {"warning", "critical"} or not code:
            raise ControlPlaneError("invalid_alert")
        if self.sender is not None:
            self.sender(f"StatsPlus collection {severity}", f"code={code[:64]} cycle={cycle_id or 'none'}")


def _canonical_team_ids(value: Any) -> set[str]:
    """Extract only IDs from the immutable NBA team registry."""

    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {str(item) for item in value if str(item) in NBA_TEAM_IDS}


def _canonical_team_codes(value: Any) -> set[str]:
    """Extract only reviewed NBA tricodes from team evidence."""

    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    codes: set[str] = set()
    for item in value:
        if isinstance(item, Mapping):
            item = item.get("tricode", item.get("abbreviation", item.get("team")))
        code = canonical_nba_team_abbreviation(item)
        if code in NBA_TEAM_TRICODES:
            codes.add(code)
    return codes


def _strict_team_ids(value: Any) -> tuple[set[str], bool]:
    """Return canonical team IDs and reject extra or duplicate identities."""

    if value is None:
        return set(), True
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set(), False
    raw = [str(item) for item in value]
    valid = len(raw) == len(set(raw)) and all(item in NBA_TEAM_IDS for item in raw)
    return ({item for item in raw if item in NBA_TEAM_IDS}, valid)


def _strict_team_codes(value: Any) -> tuple[set[str], bool]:
    """Return reviewed NBA tricodes and reject unknown or duplicate codes."""

    if value is None:
        return set(), True
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set(), False
    raw: list[str] = []
    for item in value:
        if isinstance(item, Mapping):
            item = item.get("tricode", item.get("abbreviation", item.get("team")))
        raw.append(canonical_nba_team_abbreviation(item))
    valid = len(raw) == len(set(raw)) and all(item in NBA_TEAM_TRICODES for item in raw)
    return ({item for item in raw if item in NBA_TEAM_TRICODES}, valid)


def _evidence_team_fields(evidence: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    fields: list[Mapping[str, Any]] = []
    if any(key in evidence for key in ("team_id", "tricode", "abbreviation", "team_ids", "team_tricodes")):
        fields.append(evidence)
    for key in ("rows", "records", "data", "observations", "teams"):
        items = evidence.get(key)
        if isinstance(items, list):
            fields.extend(item for item in items if isinstance(item, Mapping))
    return fields


def _registered_base_for_stream(stream_key: str, value: Any) -> bool:
    base = str(value or "").strip()
    allowed = STREAM_BASES.get(stream_key, REGISTERED_BASES)
    return base in allowed


def _evidence_bases(evidence: Mapping[str, Any]) -> set[Any]:
    bases: set[Any] = {evidence.get("base")}
    for key in ("rows", "records", "data", "observations"):
        items = evidence.get(key)
        if isinstance(items, list):
            bases.update(item.get("base") for item in items if isinstance(item, Mapping) and "base" in item)
    return bases


def _evidence_slice_pairs(evidence: Mapping[str, Any]) -> set[tuple[str, str]]:
    """Extract explicit registered Base/slice identities from accepted rows."""

    fields: list[Mapping[str, Any]] = [evidence]
    for key in ("rows", "records", "data", "observations"):
        items = evidence.get(key)
        if isinstance(items, list):
            fields.extend(item for item in items if isinstance(item, Mapping))
    default_base = str(evidence.get("base") or "").strip()
    pairs: set[tuple[str, str]] = set()
    for field in fields:
        base = str(field.get("base") or default_base).strip()
        slice_key = field.get("slice_key", field.get("slice", field.get("category")))
        if base and slice_key not in (None, ""):
            pairs.add((base, str(slice_key).strip()))
    return pairs


def _observation_matches_scope(observation: CollectionObservation, stream: PublicationStream) -> bool:
    """Ensure completeness counts only the stream's registered scope."""

    try:
        scope = json.loads(observation.scope)
    except (TypeError, json.JSONDecodeError):
        return False
    windows = set(json.loads(stream.supported_windows))
    if not windows:
        return True
    if isinstance(scope, Mapping):
        window = scope.get("window")
        if window is None:
            window = scope.get("scope")
        if window is None:
            return False
        return str(window) in windows
    return str(scope) in windows


def _completed_game_count(payload: str, *, cutoff: datetime) -> int:
    """Count completed canonical events from an Event Catalog publication."""

    try:
        document = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        return 0
    if isinstance(document, list):
        events = document
    elif isinstance(document, Mapping):
        events = document.get("events", document.get("games"))
    else:
        return 0
    if isinstance(events, list):
        count = 0
        identities: set[str] = set()
        for event in events:
            if not isinstance(event, Mapping):
                continue
            phase = (
                str(event.get("phase", event.get("season_phase", event.get("season_type", ""))))
                .strip()
                .lower()
                .replace("_", " ")
            )
            if phase not in {"regular season", "regular"}:
                continue
            game_id = event.get("nba_game_id", event.get("game_id", event.get("id")))
            if not is_completed_non_postponed_event(event) or not game_id:
                continue
            scheduled = event.get("scheduled_at", event.get("date"))
            if scheduled:
                try:
                    if _parse_datetime(str(scheduled)) > cutoff:
                        continue
                except ControlPlaneError:
                    continue
            identity = str(game_id)
            if identity not in identities:
                identities.add(identity)
                count += 1
        return count
    return 0


def _cycle_missing_streams(
    session: Session,
    engine: Engine,
    cycle: CollectionCycle,
    manifest: CollectionManifest | None,
) -> list[str]:
    """The publishing streams a cycle still owes, sorted.

    A stream is owed until its publication for the cycle's season is at or
    after the cycle's cutoff.  A later cutoff's publication replaces this
    one's, so a cycle that published (or was overtaken) owes nothing once the
    next cutoff publishes.  Once the pointer serves another season, the
    cycle's season is read from its retained publication, as a past-season
    read is; another season's publication never covers the cycle.
    """

    from app.services.database_first_activation import DatabaseFirstPublicationReader

    governed = set(
        session.scalars(
            select(GovernedNotApplicable.stream_key).where(GovernedNotApplicable.cycle_id == cycle.cycle_id)
        )
    )
    streams = _manifest_streams(session, manifest) if manifest is not None else []
    l15_ready = _manifest_l15_ready(engine, manifest)
    missing = []
    for stream in streams:
        if stream.publication_strategy in NON_PUBLISHING_STRATEGIES or stream.stream_key in governed:
            continue
        if not l15_ready and stream.stream_key.endswith("_l15"):
            # A closed Last-15 window is a designed waiting state, not missing work.
            continue
        pointer = session.get(PublicationPointer, stream.stream_key)
        publication = (
            session.get(PublicationVersion, pointer.active_publication_id)
            if pointer and pointer.active_publication_id
            else None
        )
        if publication is not None and publication.season != cycle.season:
            retained = DatabaseFirstPublicationReader._retained_rows(
                session, (stream.stream_key,), cycle.season, projection_keys=()
            )
            publication = retained[stream.stream_key][2] if stream.stream_key in retained else None
        if publication is None or _aware(publication.cutoff) < _aware(cycle.cutoff):
            missing.append(stream.stream_key)
    return sorted(missing)


def _lock_cycle(session: Session, cycle_id: str) -> CollectionCycle | None:
    """Lock and reload one cycle, so a transition sees another session's commit."""

    return session.scalar(
        select(CollectionCycle)
        .where(CollectionCycle.cycle_id == cycle_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _manifest_streams(session: Session, manifest: CollectionManifest) -> list[PublicationStream]:
    """Resolve only streams explicitly frozen into this manifest."""

    scopes = set(json.loads(manifest.scopes))
    # The manifest freezes its required scopes.  Do not re-read the current
    # activation flags here: a later operator toggle must not widen or shrink
    # an already-open cycle.
    streams = session.scalars(select(PublicationStream)).all()
    selected: list[PublicationStream] = []
    for stream in streams:
        definition = next((item for item in SURFACE_REGISTRY if item.stream_key == stream.stream_key), None)
        if definition is not None and definition.strategy == "never_schedule":
            continue
        registry_scopes = {stream.stream_key, *json.loads(stream.required_observations)}
        if definition is not None:
            registry_scopes.update({definition.scope, *definition.required})
        if scopes.intersection(registry_scopes):
            selected.append(stream)
    return selected


def _normalize_repair_group(value: Any) -> dict[str, Any]:
    """Validate one operator repair-group declaration into canonical form.

    This is the structural gate only: it rejects a malformed, duplicated,
    unknown, or unschedulable member without touching the database.  Identity,
    season, cutoff, and pointer guards need the manifest transaction and are
    checked by ``_bind_repair_group``.
    """

    if not isinstance(value, Mapping) or set(value) != {"reason", "members"}:
        raise ControlPlaneError("invalid_repair_group")
    reason = str(value.get("reason") or "").strip()
    if not reason or len(reason) > MAX_REPAIR_GROUP_REASON:
        raise ControlPlaneError("repair_group_reason_required")
    raw_members = value.get("members")
    if isinstance(raw_members, (str, bytes)) or not isinstance(raw_members, Sequence):
        raise ControlPlaneError("invalid_repair_group")
    members: dict[str, dict[str, Any]] = {}
    for entry in raw_members:
        if not isinstance(entry, Mapping) or set(entry) != {
            "stream_key",
            "expected_publication_id",
            "expected_fence",
        }:
            raise ControlPlaneError("invalid_repair_group_member")
        stream_key = str(entry["stream_key"]).strip()
        if stream_key in members:
            raise ControlPlaneError("duplicate_repair_group_member")
        definition = _surface_definition(stream_key)
        if (
            stream_key not in NBA_PUBLICATION_STREAM_KEYS
            or definition is None
            or definition.stream_key != stream_key
            or definition.strategy == "never_schedule"
        ):
            raise ControlPlaneError("unknown_repair_group_member")
        publication_id = str(entry["expected_publication_id"]).strip()
        fence = entry["expected_fence"]
        if not publication_id or isinstance(fence, bool) or not isinstance(fence, int) or fence < 0:
            raise ControlPlaneError("invalid_repair_group_member")
        members[stream_key] = {
            "stream_key": stream_key,
            "expected_publication_id": publication_id,
            "expected_fence": int(fence),
        }
    if not MIN_REPAIR_GROUP_MEMBERS <= len(members) <= MAX_REPAIR_GROUP_MEMBERS:
        raise ControlPlaneError("invalid_repair_group_membership")
    return {"reason": reason, "members": [members[key] for key in sorted(members)]}


def _bind_repair_group(
    session: Session,
    *,
    manifest: CollectionManifest,
    declaration: Mapping[str, Any],
    now: datetime,
) -> PublicationRepairGroup:
    """Persist a validated declaration against live publication identities.

    Every member must name a real publication of this manifest's season on one
    shared prior cutoff.  A member the manifest does not collect for, or whose
    named publication belongs to another stream, season, or cutoff, is
    rejected here so the manifest never becomes active around an unusable
    group.
    """

    manifest_scopes = set(json.loads(manifest.scopes))
    manifest_cutoff = _aware(manifest.cutoff)
    member_cutoffs: set[datetime] = set()
    members = list(declaration["members"])
    for member in members:
        stream_key = member["stream_key"]
        if stream_key not in manifest_scopes:
            raise ControlPlaneError("ineligible_repair_group_member")
        if session.get(PublicationStream, stream_key) is None:
            raise ControlPlaneError("unknown_repair_group_member")
        publication = session.get(
            PublicationVersion,
            member["expected_publication_id"],
        )
        if publication is None or publication.stream_key != stream_key:
            raise ControlPlaneError("unknown_repair_group_member")
        if publication.season != manifest.season:
            raise ControlPlaneError("cross_season_repair_group_member")
        member_cutoffs.add(_aware(publication.cutoff))
    # The displaced pair is one snapshot.  Members drawn from different
    # cutoffs, or from a cutoff this manifest has already moved past, do not
    # describe a state that can be replaced atomically.
    if len(member_cutoffs) != 1 or max(member_cutoffs) > manifest_cutoff:
        raise ControlPlaneError("cross_cutoff_repair_group_member")
    group = PublicationRepairGroup(
        group_id=_uuid(),
        manifest_id=manifest.manifest_id,
        season=manifest.season,
        cutoff=manifest_cutoff,
        reason=declaration["reason"],
        checksum=_checksum(_json(declaration)),
        created_at=now,
    )
    session.add(group)
    for member in members:
        session.add(
            PublicationRepairGroupMember(
                group_id=group.group_id,
                stream_key=member["stream_key"],
                expected_publication_id=member["expected_publication_id"],
                expected_fence=member["expected_fence"],
                created_at=now,
            )
        )
    return group


def _repair_group_rows(
    session: Session,
    manifest_id: str | None,
) -> tuple[PublicationRepairGroup, list[PublicationRepairGroupMember]] | None:
    """Read the declared repair group bound to one manifest, if any."""

    if not manifest_id:
        return None
    group = session.scalar(
        select(PublicationRepairGroup).where(PublicationRepairGroup.manifest_id == manifest_id)
    )
    if group is None:
        return None
    members = list(
        session.scalars(
            select(PublicationRepairGroupMember)
            .where(PublicationRepairGroupMember.group_id == group.group_id)
            .order_by(PublicationRepairGroupMember.stream_key)
        )
    )
    return group, members


def repair_group_member_streams(session: Session, manifest_id: str | None) -> frozenset[str]:
    """The stream keys currently held for grouped promotion.

    A promoted group has already consumed its declaration, so its members
    return to ordinary independent publication.
    """

    found = _repair_group_rows(session, manifest_id)
    if found is None or found[0].promoted_at is not None:
        return frozenset()
    return frozenset(member.stream_key for member in found[1])


def _collector_repair_group_view(
    session: Session,
    manifest: CollectionManifest,
    authorized_scopes: Iterable[str],
) -> dict[str, Any] | None:
    """Render the group for a collector without widening its permissions.

    A collector sees only the members it is already authorized to collect, and
    never the operator pointer guards: expected publication identities and
    fences are control-plane state that no collector scope grants.
    """

    found = _repair_group_rows(session, manifest.manifest_id)
    if found is None:
        return None
    group, members = found
    authorized = set(authorized_scopes)
    visible = [member.stream_key for member in members if member.stream_key in authorized]
    if not visible:
        return None
    return {
        "group_id": group.group_id,
        "reason": group.reason,
        "checksum": group.checksum,
        "members": visible,
        "execution": "promoted" if group.promoted_at is not None else "grouped",
    }


def _find_observation_ids(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"observation_id", "observation_ids"}:
                if isinstance(item, str):
                    found.add(item)
                elif isinstance(item, list):
                    found.update(str(candidate) for candidate in item)
            found.update(_find_observation_ids(item))
    elif isinstance(value, list):
        for item in value:
            found.update(_find_observation_ids(item))
    return found


def _catalog_rows(value: Any, *, catalog_type: str) -> list[Any] | None:
    if isinstance(value, list):
        return value if catalog_type == "event" else None
    if not isinstance(value, Mapping):
        return None
    key = "events" if catalog_type == "event" else "identities"
    alternate = "games" if catalog_type == "event" else "players"
    rows = value.get(key, value.get(alternate))
    return rows if isinstance(rows, list) else None


def _catalog_identity_ids(value: Any) -> set[str]:
    rows = _catalog_rows(value, catalog_type="athlete") or []
    identities: set[str] = set()
    for row in rows:
        if isinstance(row, Mapping):
            identity = row.get("player_id", row.get("id", row.get("identity_id")))
        else:
            identity = row
        if identity not in (None, ""):
            identities.add(str(identity).strip())
    return identities


def _required_athlete_ids(payload: str | Mapping[str, Any]) -> set[str]:
    """Derive athlete coverage from persisted Event Catalog evidence only."""

    try:
        document = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, json.JSONDecodeError):
        return set()
    rows = _catalog_rows(document, catalog_type="event") or []
    required: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        for key in ("athlete_ids", "player_ids", "participants", "identities"):
            values = row.get(key)
            if isinstance(values, Mapping):
                values = values.keys()
            if isinstance(values, (list, tuple, set, frozenset)):
                required.update(str(value).strip() for value in values if str(value).strip())
    return required


def _canonical_catalog_team(value: Any) -> str | None:
    if isinstance(value, Mapping):
        value = value.get(
            "team_id", value.get("id", value.get("tricode", value.get("abbreviation", value.get("team"))))
        )
    if value in (None, ""):
        return None
    text = str(value).strip()
    if text in NBA_TEAM_IDS:
        return text
    code = canonical_nba_team_abbreviation(text)
    return code if code in NBA_TEAM_TRICODES else None


def _event_team_evidence(row: Mapping[str, Any]) -> set[str]:
    values: list[Any] = []
    for home_key, away_key in (
        ("home_team_id", "away_team_id"),
        ("home_team", "away_team"),
        ("home_team_tricode", "away_team_tricode"),
        ("home_tricode", "away_tricode"),
    ):
        if home_key in row or away_key in row:
            values.extend((row.get(home_key), row.get(away_key)))
            break
    if not values and isinstance(row.get("teams"), (list, tuple)):
        values.extend(row["teams"])
    return {team for value in values if (team := _canonical_catalog_team(value))}


def _validate_catalog_payload(
    value: Any,
    catalog_type: str,
    *,
    min_event_games: int = 1,
    min_event_teams: int = 2,
    min_athlete_identities: int = 1,
) -> None:
    """Validate a whole-season catalog before it can become complete."""

    if catalog_type not in {"event", "athlete"}:
        raise ValueError("invalid catalog type")
    rows = _catalog_rows(value, catalog_type=catalog_type)
    max_catalog_records = (
        MAX_EVENT_CATALOG_GAMES if catalog_type == "event" else MAX_ATHLETE_CATALOG_IDENTITIES
    )
    if rows is None or not rows or len(rows) > min(MAX_RECORDS_PER_OBSERVATION, max_catalog_records):
        raise ValueError("catalog_incomplete: rows required")
    identities: set[str] = set()
    if catalog_type == "event":
        teams: set[str] = set()
        phases: set[str] = set()
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError("event row required")
            identity = row.get("nba_game_id", row.get("game_id", row.get("id")))
            if identity in (None, ""):
                raise ValueError("event identity required")
            identity_text = str(identity).strip()
            if identity_text in identities:
                raise ValueError("duplicate canonical game identity")
            identities.add(identity_text)
            row_teams = _event_team_evidence(row)
            if len(row_teams) != 2:
                raise ValueError("canonical event teams required")
            teams.update(row_teams)
            phase = row.get("phase", row.get("season_phase", row.get("season_type")))
            normalized_phase = str(phase or "").strip().lower().replace("_", " ")
            if normalized_phase not in {"regular season", "regular"}:
                raise ValueError("event phase required")
            phases.add(normalized_phase)
            status = row.get("status", row.get("status_text", row.get("status_code")))
            if "completed" in row and not isinstance(row["completed"], bool):
                raise ValueError("event completed flag invalid")
            if "is_postponed" in row and not isinstance(row["is_postponed"], bool):
                raise ValueError("event postponed flag invalid")
            if status in (None, "") and "completed" not in row:
                raise ValueError("event status required")
            if status not in (None, ""):
                status_text = str(status).strip().lower()
                if status_text not in {
                    "scheduled",
                    "final",
                    "finished",
                    "completed",
                    "closed",
                    "in progress",
                    "live",
                    "postponed",
                    "canceled",
                    "cancelled",
                    "game over",
                    "1",
                    "2",
                    "3",
                } and not status_text.startswith("final"):
                    raise ValueError("event status invalid")
            scheduled = row.get("scheduled_at", row.get("date", row.get("game_date")))
            if scheduled in (None, ""):
                raise ValueError("event date required")
            try:
                _parse_datetime(str(scheduled))
            except ControlPlaneError as error:
                raise ValueError("event date invalid") from error
        if len(identities) < max(1, int(min_event_games)):
            raise ValueError("catalog_incomplete: event volume below bound")
        if len(teams) < max(2, int(min_event_teams)):
            raise ValueError("catalog_incomplete: team coverage below bound")
        if not phases:
            raise ValueError("catalog_incomplete: governed evidence missing")
        return

    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("athlete roster row required")
        identity = row.get("player_id", row.get("id", row.get("identity_id")))
        if identity in (None, ""):
            raise ValueError("athlete identity required")
        identity_text = str(identity).strip()
        if identity_text in identities:
            raise ValueError("duplicate athlete identity")
        identities.add(identity_text)
        if _canonical_catalog_team(row.get("team_id", row.get("team", row.get("tricode")))) is None:
            raise ValueError("athlete team evidence required")
        if not str(row.get("status", row.get("phase", "active"))).strip():
            raise ValueError("athlete roster status required")
        coverage = row.get("event_ids", row.get("game_ids", row.get("games")))
        if not isinstance(coverage, (list, tuple, set, frozenset)) or not coverage:
            raise ValueError("athlete season coverage required")
    if len(identities) < max(1, int(min_athlete_identities)):
        raise ValueError("catalog_incomplete: athlete volume below bound")


def _validate_observation_scope_identity(
    value: Any,
    *,
    observation_type: str,
    scope: Any,
) -> None:
    """Reject team-scoped opponent envelopes whose rows name another team."""

    if observation_type not in {"shot_types_opponent", "shot_zones_opponent"}:
        return
    if not isinstance(scope, Mapping) or "team_id" not in scope:
        raise ValueError("opponent team scope required")
    try:
        scoped_team_id = int(scope["team_id"])
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError("opponent team scope invalid") from error
    if not isinstance(value, Mapping) or not isinstance(value.get("records"), list):
        raise ValueError("opponent observation rows required")
    for record in value["records"]:
        try:
            team_id = int(record["team_id"])
        except (KeyError, TypeError, ValueError, OverflowError) as error:
            raise ValueError("opponent observation team invalid") from error
        if team_id != scoped_team_id:
            raise ValueError("opponent observation team mismatch")


def _validate_team_rating_window_scope(
    scope: Any,
    *,
    observation_type: str,
    season: str,
    cutoff: datetime,
) -> None:
    """Bind a league-wide rating observation to its issued endpoint window.

    The read is ``LastNGames`` 0 or 15 up to the manifest's slate date, with
    no team and no start date, exactly as the descriptor issued it.
    """

    if observation_type != DEFENSIVE_RATING_OBSERVATION:
        return
    if not isinstance(scope, Mapping):
        raise ControlPlaneError("manifest_scope_mismatch")
    window = str(scope.get("window", "")).casefold()
    endpoint_window = scope.get("endpoint_window")
    if (
        window not in {"season", "l15"}
        or scope.get("season") != season
        or scope.get("season_type") != "Regular Season"
        or scope.get("phase") != "Regular Season"
        or scope.get("value_mode") != "rating"
        or "team_id" in scope
        or not isinstance(endpoint_window, Mapping)
        or endpoint_window.get("last_n_games") != (15 if window == "l15" else 0)
        or endpoint_window.get("date_from") is not None
        or endpoint_window.get("date_to") != slate_date_for_instant(cutoff).strftime("%m/%d/%Y")
    ):
        raise ControlPlaneError("manifest_scope_mismatch")


def _validate_opponent_window_scope(
    scope: Any,
    *,
    observation_type: str,
    season: str,
    cutoff: datetime,
    l15_date_from_by_team: Mapping[int, str],
) -> None:
    """Bind team-window observations to the exact issued endpoint window."""

    if observation_type not in {"shot_types_opponent", "shot_zones_opponent"}:
        return
    if not isinstance(scope, Mapping):
        raise ControlPlaneError("manifest_scope_mismatch")
    window = str(scope.get("window", "")).casefold()
    endpoint_window = scope.get("endpoint_window")
    expected_last_n = 15 if window == "l15" else 0 if window == "season" else None
    expected_date_to = slate_date_for_instant(cutoff).strftime("%m/%d/%Y")
    expected_value_mode = "totals_with_minutes"
    try:
        team_id = int(scope.get("team_id"))
    except (TypeError, ValueError, OverflowError):
        raise ControlPlaneError("manifest_scope_mismatch") from None
    expected_date_from = l15_date_from_by_team.get(team_id) if window == "l15" else None
    if window == "l15" and (
        expected_date_from is None
        or not isinstance(endpoint_window, Mapping)
        or endpoint_window.get("date_from") != expected_date_from
    ):
        raise ControlPlaneError("provider_window_unverified")
    if (
        expected_last_n is None
        or scope.get("season") != season
        or scope.get("season_type") != "Regular Season"
        or scope.get("phase") != "Regular Season"
        or scope.get("value_mode") != expected_value_mode
        or not isinstance(endpoint_window, Mapping)
        or endpoint_window.get("last_n_games") != expected_last_n
        or endpoint_window.get("date_from") != expected_date_from
        or endpoint_window.get("date_to") != expected_date_to
    ):
        raise ControlPlaneError("manifest_scope_mismatch")


def _validate_observation_payload(
    value: Any,
    *,
    observation_type: str,
    min_event_catalog_games: int = 1,
    min_event_catalog_teams: int = 2,
    min_athlete_catalog_identities: int = 1,
) -> None:
    """Run the closed registry validator before durable observation insert."""

    if observation_type in {"event_catalog", "athlete_catalog"}:
        _validate_catalog_payload(
            value,
            "event" if observation_type == "event_catalog" else "athlete",
            # Envelope acceptance retains incomplete-but-well-formed catalog
            # observations; governed equality decides whether publication can
            # be complete.
            min_event_games=1,
            min_event_teams=2,
            min_athlete_identities=1,
        )
        _validate_payload_shape(value)
        return
    expected_base = OBSERVATION_BASES.get(observation_type)
    if expected_base is not None:
        if not isinstance(value, Mapping):
            raise ValueError("registry payload must be an object")
        root_base = value.get("base")
        if root_base not in (None, expected_base):
            raise ValueError("observation base mismatch")
        rows = None
        for key in ("rows", "records", "data", "observations"):
            if key in value:
                rows = value[key]
                break
        if not isinstance(rows, list) or not rows or not all(isinstance(row, Mapping) for row in rows):
            raise ValueError("registered observation rows required")
        for row in rows:
            row_base = row.get("base", expected_base)
            if row_base != expected_base:
                raise ValueError("observation base mismatch")
            if not any(key in row for key in ("slice_key", "slice", "category")):
                raise ValueError("observation slice required")
    elif isinstance(value, Mapping):
        for key in ("rows", "records", "data", "observations"):
            if key in value and (
                not isinstance(value[key], list)
                or not value[key]
                or not all(isinstance(row, Mapping) for row in value[key])
            ):
                raise ValueError("observation rows malformed")
    if value is None or value == {} or value == []:
        raise ValueError("empty payload")
    if isinstance(value, list):
        if not value or not all(isinstance(item, Mapping) for item in value):
            raise ValueError("generic payload")
        for item in value:
            _validate_record_invariants(item)
    elif isinstance(value, Mapping):
        collection_keys = {
            "rows",
            "records",
            "data",
            "events",
            "games",
            "identities",
            "players",
            "teams",
            "observations",
            "team_ids",
            "team_tricodes",
            "base",
        }
        if not collection_keys.intersection(value):
            raise ValueError("generic payload")
        for key in (
            "rows",
            "records",
            "data",
            "events",
            "games",
            "identities",
            "players",
            "teams",
            "observations",
        ):
            if key in value and isinstance(value[key], (list, tuple)) and not value[key]:
                raise ValueError("empty collection")
        for key in ("participants", "participant_ids"):
            if key in value:
                participants = value[key]
                if not isinstance(participants, (list, tuple, set)) or not participants:
                    raise ValueError("participants required")
        _validate_record_invariants(value)
    _validate_payload_shape(value)


def _validate_record_invariants(value: Mapping[str, Any]) -> None:
    """Validate explicit identity/category/percentage/count evidence."""

    for key, child in value.items():
        lower = str(key).lower()
        if lower in {"percentage", "percent", "pct"} and (
            not isinstance(child, (int, float))
            or isinstance(child, bool)
            or not math.isfinite(float(child))
            or not 0 <= float(child) <= 100
        ):
            raise ValueError("invalid percentage")
        if lower in {"share", "rate", "ratio"} and (
            not isinstance(child, (int, float))
            or isinstance(child, bool)
            or not math.isfinite(float(child))
            or not 0 <= float(child) <= 1
        ):
            raise ValueError("invalid percentage")
        if "category" in lower and child in (None, ""):
            raise ValueError("category required")
        if lower in {"player_id", "team_id", "game_id", "nba_game_id", "identity_id"} and child in (None, ""):
            raise ValueError("identity required")
        if lower in {"games_played", "game_count", "volume", "possessions", "field_goal_attempts"} and (
            isinstance(child, bool)
            or not isinstance(child, (int, float))
            or child < 0
            or child > MAX_RECORDS_PER_OBSERVATION
        ):
            raise ValueError("invalid historical volume")
    for key in ("rows", "records", "events", "games", "identities", "players", "teams", "observations"):
        records = value.get(key)
        if isinstance(records, list):
            if len(records) > MAX_RECORDS_PER_OBSERVATION:
                raise ValueError("payload volume exceeds limit")
            for record in records:
                if isinstance(record, Mapping):
                    _validate_record_invariants(record)


def _validate_payload_shape(value: Any, *, _count: list[int] | None = None, _depth: int = 0) -> None:
    """Apply generic envelope safety plus schema-neutral count invariants.

    Stream-specific fields remain owned by the persisted surface registry; the
    generic checks here only cover properties that are unsafe for every stats
    payload (finite numbers, non-negative counts, and made <= attempted).
    """
    counter = _count or [0]
    counter[0] += 1
    if counter[0] > MAX_PAYLOAD_VALUES or _depth > MAX_PAYLOAD_DEPTH:
        raise ValueError("payload volume exceeds limit")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite value")
    if isinstance(value, dict):
        unresolved = value.get("unresolved_identities")
        if unresolved:
            raise UnresolvedIdentityError("identity unresolved")
        for key, child in value.items():
            if not isinstance(key, str) or len(key) > 512:
                raise ValueError("invalid payload key")
            lower = key.lower()
            if (
                isinstance(child, (int, float))
                and not isinstance(child, bool)
                and (
                    not math.isfinite(float(child))
                    or (
                        any(
                            marker in lower
                            for marker in (
                                "count",
                                "made",
                                "attempted",
                                "points",
                                "rebounds",
                                "assists",
                                "minutes",
                            )
                        )
                        and child < 0
                    )
                )
            ):
                raise ValueError("invalid numeric value")
            if key.endswith("_made"):
                attempted_value = value.get(key[:-5] + "_attempted")
                if isinstance(attempted_value, (int, float)) and child > attempted_value:
                    raise ValueError("made exceeds attempted")
            _validate_payload_shape(child, _count=counter, _depth=_depth + 1)
    elif isinstance(value, list):
        for child in value:
            _validate_payload_shape(child, _count=counter, _depth=_depth + 1)


def _parse_datetime(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ControlPlaneError("invalid_timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ControlPlaneError("invalid_timestamp") from error
    if parsed.tzinfo is None:
        raise ControlPlaneError("invalid_timestamp")
    return parsed.astimezone(UTC)


FALLBACK_EVIDENCE_KIND = "ledger_fallback_evidence"
BOX_SCORE_DIFFERENCE_KIND = "ledger_box_score_difference"


def reconciliation_item_view(row: ReconciliationItem) -> dict[str, Any]:
    """An item as operators read it; only fallback-evidence and box-score items' details, which name a game, are shown."""

    view = {
        "item_id": row.item_id,
        "season": row.season,
        "kind": row.kind,
        "reason": row.reason,
        "status": row.status,
    }
    if row.kind in {FALLBACK_EVIDENCE_KIND, BOX_SCORE_DIFFERENCE_KIND}:
        view["details"] = json.loads(row.details)
    return view


def _valid_season(season: str) -> bool:
    if not isinstance(season, str) or len(season) != 7 or season[4] != "-":
        return False
    try:
        return int(season[:4]) + 1 == 2000 + int(season[5:])
    except ValueError:
        return False


__all__ = [
    "CURRENT_ENVELOPE_VERSION",
    "SURFACE_REGISTRY",
    "CollectionControlService",
    "CollectionOperationsService",
    "CollectorClaims",
    "CollectorLeaseGrant",
    "CollectorTokenService",
    "ControlPlaneError",
    "EmailAlertAdapter",
    "ObservationIngestionService",
    "ObservationReceipt",
    "OperatorActionResult",
    "PublicationService",
    "SeasonCutover",
    "SurfaceDefinition",
    "composing_ledger_manifest",
    "decompress_gzip_limited",
    "publication_withdrawn",
    "reconciliation_item_view",
]
