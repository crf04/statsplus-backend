"""Database-first publication reads and activation validation seams.

The collection control plane owns immutable publication versions and one
fenced pointer per stream.  This module is the deliberately small read-side
authority used by the public Matchups path and by offline validation tools:
it never constructs a provider, never refreshes a legacy table, and serves an
active last-good version even when its age is stale.
"""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
from copy import copy
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, date, datetime
from enum import StrEnum
from math import isfinite
from threading import Lock
from typing import Any, NamedTuple, Protocol

from sqlalchemy import and_, case, distinct, exists, false, func, null, or_, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased, defer, sessionmaker

from app.domain.nba_teams import NBA_TEAM_ID_TO_TRICODE
from app.domain.publication_integrity import (
    publication_payload_checksum,
    publication_payload_matches_checksum,
)
from app.domain.rebound_types import REBOUND_TYPE_WIRE_NAMES, REBOUND_TYPES_BASE
from app.domain.slate_time import slate_date_for_instant
from app.domain.team_matchup_taxonomy import (
    PLAY_TYPES,
    SHOT_TYPE_SLICES,
    SHOT_TYPE_STORED_TO_DISPLAY,
    SHOT_ZONE_SLICES,
)
from app.models.collection_control import (
    PublicationPointer,
    PublicationPointerHistory,
    PublicationStream,
    PublicationVersion,
)
from app.models.player_game_log import PublicationPlayerGameLog
from app.services.collection_control import (
    COUPLED_PUBLICATION_STREAM_FAMILIES,
    ControlPlaneError,
    PublicationService,
    coupled_left_behind,
    publication_withdrawn,
)
from app.services.ledger_derivations import ASSIST_DERIVED_METRICS
from app.services.publication_authority import verify_publication_authority
from app.services.serving_season import (
    PRIOR_SEASON_STATUS,
    READINESS_RULES,
    next_season,
    readiness_rule,
    serves_prior_season,
)
from app.services.team_matchup_publications import (
    NBA_PUBLICATION_STREAM_KEYS,
    PublicationGovernanceUnavailable,
    publication_base_for_stream,
    validate_publication_rows,
)
from app.services.traditional_opponent_publications import (
    FRACTIONAL_COUNT_METRICS,
    TraditionalOpponentFormat,
    TraditionalOpponentFormatError,
    is_traditional_opponent_stream,
    validate_traditional_opponent_team,
)

UTC = UTC


class PublicationPayloadError(ValueError):
    """An immutable publication payload is not safe to serve as facts.

    ``reason`` carries the owning module's stable refusal code when there is
    one, so a caller can distinguish "this deployment no longer reads that
    format" from "these bytes are malformed" without parsing a message.
    """

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        self.reason = reason
        super().__init__(message)


def _reject_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


#: The stable refusal reason a legacy writer receives once its stream is
#: activated.  Callers that distinguish this refusal from an unreadable
#: control plane compare against this constant, not against a literal.
LEGACY_WRITE_FENCED = "legacy_write_fenced"

#: The four player-Diet publication streams.  Their payloads are whole-season
#: documents (~2 MB JSON per capture) whose decoded facts are a pure function
#: of the immutable publication row they name, so the read-authority caches
#: the decode per stream under that row's identity.
_PLAYER_DIET_PUBLICATION_BASES = {
    "synergy_play_types": "play_types",
    "grouped_shot_types": "shot_types",
    "exact_shot_zones": "shot_zones",
    "player_assist_locations": "assist_locations",
    "player_rebound_types": REBOUND_TYPES_BASE,
}

#: The ledger-composed Rebound Types team streams, whose rows are keyed by the
#: six provider field names instead of the assist-location vocabulary.
_REBOUND_TYPE_TEAM_STREAMS = frozenset({"rebound_types_season", "rebound_types_l15"})
_TEAM_WINDOW_STREAM_KEYS = (
    frozenset(
        {
            "traditional_opponent_season",
            "traditional_opponent_l15",
            "assist_locations_season",
            "assist_locations_l15",
        }
    )
    | _REBOUND_TYPE_TEAM_STREAMS
    | NBA_PUBLICATION_STREAM_KEYS
)
#: Streams whose decode is cached per immutable publication row.
_DECODE_CACHED_STREAM_KEYS = frozenset(_PLAYER_DIET_PUBLICATION_BASES) | _TEAM_WINDOW_STREAM_KEYS


class LegacyWriteFenceProtocol(Protocol):
    """Typed seam used by every legacy writer inside its transaction."""

    def assert_writable(self, stream_key: str, *, connection: Connection | None = None) -> None: ...


# These are intentionally independent of the provider refresh windows.  A
# publication's age describes the product fact, while a provider's age
# describes how it was obtained.
PUBLICATION_FRESHNESS_SECONDS: dict[str, int] = {
    "cutoff_current": 60 * 60,
    "daily_recheck": 24 * 60 * 60,
    "seven_day": 7 * 24 * 60 * 60,
    "request_time": 0,
}


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _payload_rows(payload: Any, *, stream_key: str) -> tuple[Mapping[str, Any], ...]:
    """Return only the documented row envelope; reject lossy coercions."""

    rows: Any = payload
    if isinstance(payload, Mapping):
        rows = payload.get("rows")
        if not isinstance(rows, list):
            raise PublicationPayloadError(f"{stream_key} publication must contain a rows list")
    if not isinstance(rows, list):
        raise PublicationPayloadError(f"{stream_key} publication rows are invalid")
    result: list[Mapping[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise PublicationPayloadError(f"{stream_key} publication row {index} is not an object")
        result.append(row)
    return tuple(result)


def _required(row: Mapping[str, Any], key: str, *, stream_key: str) -> Any:
    if key not in row or row[key] is None:
        raise PublicationPayloadError(f"{stream_key} publication row is missing {key}")
    return row[key]


def _strict_int(value: Any, *, field: str, stream_key: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PublicationPayloadError(f"{stream_key} publication field {field} must be an integer")
    if minimum is not None and value < minimum:
        raise PublicationPayloadError(f"{stream_key} publication field {field} is out of range")
    return value


def _strict_float(
    value: Any,
    *,
    field: str,
    stream_key: str,
    minimum: float | None = None,
) -> float:
    if isinstance(value, bool):
        raise PublicationPayloadError(f"{stream_key} publication field {field} must be numeric")
    if not isinstance(value, (int, float)):
        raise PublicationPayloadError(f"{stream_key} publication field {field} must be numeric")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise PublicationPayloadError(f"{stream_key} publication field {field} must be numeric") from error
    if not isfinite(result) or (minimum is not None and result < minimum):
        raise PublicationPayloadError(f"{stream_key} publication field {field} is out of range")
    return result


def _strict_text(value: Any, *, field: str, stream_key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PublicationPayloadError(f"{stream_key} publication field {field} must be non-empty text")
    return value.strip()


def _strict_date(value: Any, *, field: str, stream_key: str) -> date:
    if isinstance(value, datetime):
        return _utc(value).date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise PublicationPayloadError(f"{stream_key} publication field {field} must be an ISO date")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise PublicationPayloadError(
            f"{stream_key} publication field {field} must be an ISO date"
        ) from error


def _strict_mapping(value: Any, *, field: str, stream_key: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not value:
        raise PublicationPayloadError(f"{stream_key} publication field {field} must be a non-empty object")
    return value


def decode_player_game_logs(payload: Any, *, season: str | None = None) -> tuple[Any, ...]:
    """Decode the canonical player-log payload into repository records.

    The local import keeps the control-plane reader independent of the legacy
    table implementation while returning the exact type consumed by both the
    Matchups and Selection services.
    """

    from app.domain.pbp_metrics import PBP_COUNTS, PBP_DISTANCES
    from app.services.player_game_log_repository import PUBLICATION_ONLY, PlayerGameLogRecord

    stream_key = "player_game_logs"
    decoded = []
    required = tuple(
        name for name in PlayerGameLogRecord.__dataclass_fields__ if name not in PUBLICATION_ONLY
    )
    for row in _payload_rows(payload, stream_key=stream_key):
        for key in required:
            _required(row, key, stream_key=stream_key)
        row_season = _strict_text(row["season"], field="season", stream_key=stream_key)
        if season is not None and row_season != season:
            raise PublicationPayloadError("player_game_logs publication season mismatch")
        season_type = _strict_text(row["season_type"], field="season_type", stream_key=stream_key)
        if season_type != "Regular Season":
            raise PublicationPayloadError("player_game_logs publication is not Regular Season")
        if not isinstance(row["is_home"], bool):
            raise PublicationPayloadError("player_game_logs publication is_home must be boolean")
        values = {
            "season": row_season,
            "season_type": season_type,
            "player_id": _strict_int(row["player_id"], field="player_id", stream_key=stream_key, minimum=1),
            "game_id": _strict_text(row["game_id"], field="game_id", stream_key=stream_key),
            "player_name": _strict_text(row["player_name"], field="player_name", stream_key=stream_key),
            "game_date": _strict_date(row["game_date"], field="game_date", stream_key=stream_key),
            "team_id": _strict_int(row["team_id"], field="team_id", stream_key=stream_key, minimum=1),
            "team_tricode": _strict_text(row["team_tricode"], field="team_tricode", stream_key=stream_key),
            "opponent_team_id": _strict_int(
                row["opponent_team_id"], field="opponent_team_id", stream_key=stream_key, minimum=1
            ),
            "opponent_team_tricode": _strict_text(
                row["opponent_team_tricode"], field="opponent_team_tricode", stream_key=stream_key
            ),
            "is_home": row["is_home"],
            "minutes": _strict_float(row["minutes"], field="minutes", stream_key=stream_key, minimum=0),
        }
        integer_fields = (
            "points",
            "rebounds",
            "assists",
            "field_goals_made",
            "field_goals_attempted",
            "three_pointers_made",
            "three_pointers_attempted",
            "free_throws_made",
            "free_throws_attempted",
            "offensive_rebounds",
            "defensive_rebounds",
            "turnovers",
            "steals",
            "blocks",
            "personal_fouls",
        )
        for field in integer_fields:
            values[field] = _strict_int(row[field], field=field, stream_key=stream_key, minimum=0)
        usage_pct = row.get("usage_pct")
        if usage_pct is not None:
            usage_pct = _strict_float(usage_pct, field="usage_pct", stream_key=stream_key, minimum=0)
            if usage_pct > 100:
                raise PublicationPayloadError(
                    "player_game_logs publication field usage_pct must be at most 100"
                )
        values["usage_pct"] = usage_pct
        for field in PBP_COUNTS:
            if row.get(field) is not None:
                values[field] = _strict_int(row[field], field=field, stream_key=stream_key, minimum=0)
        for field in ("pbp_unassisted_fgm", "pbp_and_one_trips"):
            if values.get(field, 0) > values["field_goals_made"]:
                raise PublicationPayloadError(f"{field} exceeds field_goals_made")
        for field in PBP_DISTANCES:
            if row.get(field) is not None:
                values[field] = _strict_float(row[field], field=field, stream_key=stream_key, minimum=0)
        if row.get("pbp_shot_quality") is not None:
            quality = _strict_float(
                row["pbp_shot_quality"], field="pbp_shot_quality", stream_key=stream_key, minimum=0
            )
            if quality > 1.5:
                raise PublicationPayloadError("pbp_shot_quality exceeds 1.5")
            values["pbp_shot_quality"] = quality
        decoded.append(PlayerGameLogRecord(**values))
    if not decoded:
        raise PublicationPayloadError("player_game_logs publication is empty")
    return tuple(decoded)


def decode_player_diet(payload: Any, *, base: str, retrieved_at: datetime) -> tuple[Any, ...]:
    """Decode one governed player-Diet stream without filling defaults."""

    from app.services.player_diet import (
        PLAYER_DIET_BASES,
        PlayerDietFact,
        decode_play_type_events,
        decode_shot_type_shooting,
    )

    stream_key = {
        "play_types": "synergy_play_types",
        "shot_types": "grouped_shot_types",
        "shot_zones": "exact_shot_zones",
        "assist_locations": "player_assist_locations",
        REBOUND_TYPES_BASE: "player_rebound_types",
    }.get(base)
    if stream_key is None or base not in PLAYER_DIET_BASES:
        raise PublicationPayloadError(f"unsupported player Diet publication base {base}")
    if isinstance(payload, Mapping) and payload.get("base") not in (None, base):
        raise PublicationPayloadError(f"{stream_key} publication base mismatch")
    rows = _payload_rows(payload, stream_key=stream_key)
    result = []
    expected_units = {
        "play_types": "possessions",
        "shot_types": "field_goal_attempts",
        "shot_zones": "field_goal_attempts",
        "assist_locations": "assists",
        REBOUND_TYPES_BASE: "rebounds",
    }
    expected_providers = {
        "play_types": "nba_synergy",
        "shot_types": "nba_stats",
        "shot_zones": "nba_stats",
        "assist_locations": "pbp_stats",
        REBOUND_TYPES_BASE: "pbp_stats",
    }
    allowed_slices = {
        "play_types": set(PLAY_TYPES),
        "shot_types": set(SHOT_TYPE_SLICES),
        "shot_zones": set(SHOT_ZONE_SLICES),
        "assist_locations": {
            "Arc3Assists",
            "Corner3Assists",
            "AtRimAssists",
            "ShortMidRangeAssists",
            "LongMidRangeAssists",
        },
        REBOUND_TYPES_BASE: set(REBOUND_TYPE_WIRE_NAMES),
    }
    identities: set[tuple[int, str]] = set()
    for row in rows:
        for field in (
            "player_id",
            "slice_key",
            "share",
            "volume",
            "games_played",
            "volume_unit",
            "provider",
        ):
            _required(row, field, stream_key=stream_key)
        if (
            _strict_text(row["volume_unit"], field="volume_unit", stream_key=stream_key)
            != expected_units[base]
        ):
            raise PublicationPayloadError(f"{stream_key} publication volume unit mismatch")
        if _strict_text(row["provider"], field="provider", stream_key=stream_key) != expected_providers[base]:
            raise PublicationPayloadError(f"{stream_key} publication provider mismatch")
        player_id = _strict_int(row["player_id"], field="player_id", stream_key=stream_key, minimum=1)
        slice_key = _strict_text(row["slice_key"], field="slice_key", stream_key=stream_key)
        if slice_key not in allowed_slices[base]:
            raise PublicationPayloadError(f"{stream_key} publication slice is unsupported")
        identity = (player_id, slice_key)
        if identity in identities:
            raise PublicationPayloadError(f"{stream_key} publication repeats a fact")
        identities.add(identity)
        share = _strict_float(row["share"], field="share", stream_key=stream_key, minimum=0)
        if share > 1:
            raise PublicationPayloadError(f"{stream_key} publication share is out of range")
        result.append(
            PlayerDietFact(
                player_id=player_id,
                base=base,
                # Publications retain the provider's stable stored identity.  The
                # rest of the Diet domain (qualifiers, baselines, and response
                # facts) uses the display identity, so translate at this read
                # boundary without changing the immutable payload on disk.
                slice_key=(SHOT_TYPE_STORED_TO_DISPLAY[slice_key] if base == "shot_types" else slice_key),
                share=share,
                volume=_strict_float(row["volume"], field="volume", stream_key=stream_key, minimum=0),
                games_played=_strict_int(
                    row["games_played"], field="games_played", stream_key=stream_key, minimum=1
                ),
                volume_unit=expected_units[base],
                provider=expected_providers[base],
                # Optional additional evidence on the same row.  A publication
                # composed before the split was retained still decodes; the
                # Shooting Type profile reports those slices as unavailable
                # rather than inventing a two/three-point division.
                shooting=(decode_shot_type_shooting(row.get("shooting")) if base == "shot_types" else None),
                # Like the split: a Publication composed before
                # crf04/statsplus#416, or an unusable pair, is no evidence.
                play_type_events=(decode_play_type_events(row) if base == "play_types" else None),
            )
        )
    if not result:
        raise PublicationPayloadError(f"{stream_key} publication is empty")
    return tuple(result)


@dataclass(frozen=True, slots=True)
class PlayerShotZoneProfileRow:
    """One player's wide Zone Shooting evidence, exactly as published.

    ``categories`` holds every provider category, including the two corner
    sides and ``Backcourt``, each mapping ``FGM``/``FGA``/``FG_PCT`` to a
    number or to ``None``.  ``None`` means the provider reported no such shot,
    and it must stay ``None``: the profile's league ``PTS%+`` reference is a
    mean that skips missing cells, so substituting zero would change every
    other player's row.
    """

    player_id: int
    player_name: str
    team_id: int
    team_abbreviation: str
    age: float
    nickname: str
    categories: Mapping[str, Mapping[str, float | None]]


def decode_player_shot_zones(payload: Any) -> tuple[PlayerShotZoneProfileRow, ...]:
    """Decode only the auxiliary Zone Shooting profile section.

    The five-slice Diet facts on the same publication are decoded by
    ``decode_player_diet``, which already owns that fact model; duplicating its
    validation here would give the two consumers two different opinions of the
    same rows.  This decoder covers what the Diet fact model has no place for:
    the wider profile vocabulary the "Zone Shooting" tab renders.

    Both decoders must accept a candidate before it is activated, because the
    publication serves both readers.
    """

    from app.domain.player_shot_zone_taxonomy import (
        PLAYER_SHOT_ZONE_PROFILE_CATEGORIES,
        PLAYER_SHOT_ZONE_PROFILE_METRICS,
        player_shot_zone_profile_violation,
    )

    stream_key = "exact_shot_zones"
    if not isinstance(payload, Mapping):
        raise PublicationPayloadError(f"{stream_key} publication must be an object")
    if payload.get("base") not in (None, "shot_zones"):
        raise PublicationPayloadError(f"{stream_key} publication base mismatch")
    profile = _strict_mapping(payload.get("profile"), field="profile", stream_key=stream_key)
    if profile.get("value_mode") != "PerGame":
        # The tab has always shown per-game counts.  A Totals payload would
        # render silently, and every number on the tab would be wrong.
        raise PublicationPayloadError(f"{stream_key} publication profile value mode mismatch")
    if set(profile.get("categories") or ()) != set(PLAYER_SHOT_ZONE_PROFILE_CATEGORIES) or set(
        profile.get("metrics") or ()
    ) != set(PLAYER_SHOT_ZONE_PROFILE_METRICS):
        raise PublicationPayloadError(f"{stream_key} publication profile taxonomy mismatch")
    rows = profile.get("rows")
    if not isinstance(rows, list) or not rows:
        raise PublicationPayloadError(f"{stream_key} publication profile is empty")
    result: list[PlayerShotZoneProfileRow] = []
    identities: set[int] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            raise PublicationPayloadError(f"{stream_key} publication profile row is not an object")
        for field in (
            "player_id",
            "player_name",
            "team_id",
            "team_abbreviation",
            "age",
            "nickname",
            "categories",
        ):
            _required(row, field, stream_key=stream_key)
        player_id = _strict_int(row["player_id"], field="player_id", stream_key=stream_key, minimum=1)
        if player_id in identities:
            raise PublicationPayloadError(f"{stream_key} publication profile repeats a player")
        identities.add(player_id)
        source = _strict_mapping(row["categories"], field="categories", stream_key=stream_key)
        if set(source) != set(PLAYER_SHOT_ZONE_PROFILE_CATEGORIES):
            raise PublicationPayloadError(f"{stream_key} publication profile taxonomy mismatch")
        categories: dict[str, dict[str, float | None]] = {}
        for category in PLAYER_SHOT_ZONE_PROFILE_CATEGORIES:
            values = _strict_mapping(source[category], field=category, stream_key=stream_key)
            if set(values) != set(PLAYER_SHOT_ZONE_PROFILE_METRICS):
                raise PublicationPayloadError(f"{stream_key} publication profile taxonomy mismatch")
            violation = player_shot_zone_profile_violation(values)
            if violation is not None:
                raise PublicationPayloadError(f"{stream_key} publication profile {category}: {violation}")
            categories[category] = {
                metric: (
                    None
                    if values[metric] is None
                    else _strict_float(
                        values[metric],
                        field=f"{category}.{metric}",
                        stream_key=stream_key,
                        minimum=0,
                    )
                )
                for metric in PLAYER_SHOT_ZONE_PROFILE_METRICS
            }
        result.append(
            PlayerShotZoneProfileRow(
                player_id=player_id,
                player_name=_strict_text(row["player_name"], field="player_name", stream_key=stream_key),
                team_id=_strict_int(row["team_id"], field="team_id", stream_key=stream_key, minimum=1),
                team_abbreviation=_strict_text(
                    row["team_abbreviation"],
                    field="team_abbreviation",
                    stream_key=stream_key,
                ),
                age=_strict_float(row["age"], field="age", stream_key=stream_key, minimum=0),
                nickname=_strict_text(row["nickname"], field="nickname", stream_key=stream_key),
                categories=categories,
            )
        )
    return tuple(result)


def decode_player_per36(payload: Any, *, season: str | None = None) -> tuple[Any, ...]:
    """Decode the immutable per-36 ledger rows without lossy coercion.

    The ledger derives these rows from canonical game facts.  Keeping the
    decoder here makes the read-side boundary just as strict as game logs and
    prevents an activated payload from silently falling back to the legacy
    ``player_per36_stats`` table when one column is malformed.
    """

    from app.services.ledger_derivations import PlayerPer36Fact

    stream_key = "player_per36"
    fields = tuple(PlayerPer36Fact.__dataclass_fields__)
    result = []
    for row in _payload_rows(payload, stream_key=stream_key):
        for field in fields:
            _required(row, field, stream_key=stream_key)
        row_season = _strict_text(row["season"], field="season", stream_key=stream_key)
        if season is not None and row_season != season:
            raise PublicationPayloadError("player_per36 publication season mismatch")
        values: dict[str, Any] = {"season": row_season}
        values["player_id"] = _strict_int(
            row["player_id"], field="player_id", stream_key=stream_key, minimum=1
        )
        for field in fields:
            if field in {"season", "player_id"}:
                continue
            if field == "team_ids_at_game":
                team_ids = row[field]
                if not isinstance(team_ids, (list, tuple)) or not team_ids:
                    raise PublicationPayloadError(
                        f"{stream_key} publication field team_ids_at_game is invalid"
                    )
                values[field] = tuple(
                    _strict_int(
                        team_id,
                        field="team_ids_at_game",
                        stream_key=stream_key,
                        minimum=1,
                    )
                    for team_id in team_ids
                )
                continue
            if field == "game_count":
                values[field] = _strict_int(row[field], field=field, stream_key=stream_key, minimum=1)
                continue
            values[field] = _strict_float(row[field], field=field, stream_key=stream_key, minimum=0)
        result.append(PlayerPer36Fact(**values))
    if not result:
        raise PublicationPayloadError("player_per36 publication is empty")
    if len({row.player_id for row in result}) != len(result):
        raise PublicationPayloadError("player_per36 publication repeats a player")
    return tuple(result)


@dataclass(frozen=True, slots=True)
class PublicationTeamWindowRow:
    """Validated row from a TeamWindowMetric publication."""

    team_id: int
    team_tricode: str
    game_ids: tuple[str, ...]
    game_count: int
    per48: Mapping[str, float]
    league_average: Mapping[str, float]
    population_sigma: Mapping[str, float]
    competition_rank: Mapping[str, int]


def decode_team_window(payload: Any, *, stream_key: str) -> tuple[PublicationTeamWindowRow, ...]:
    """Decode a complete, immutable team-window publication.

    Traditional-opponent payloads do not have one metric taxonomy: they have a
    format, and this deployment reads exactly the formats
    ``traditional_opponent_publications`` supports.  That module owns
    recognition and the format's own invariants, so widening what new
    publications produce never retroactively invalidates an active one.
    """

    publication_base = publication_base_for_stream(stream_key)
    supported = (
        {
            "traditional_opponent_season",
            "traditional_opponent_l15",
            "assist_locations_season",
            "assist_locations_l15",
        }
        | _REBOUND_TYPE_TEAM_STREAMS
        | NBA_PUBLICATION_STREAM_KEYS
    )
    if stream_key not in supported:
        raise PublicationPayloadError(f"unsupported team-window publication {stream_key}")
    rows = _payload_rows(payload, stream_key=stream_key)
    ledger_metrics = None
    traditional_family = is_traditional_opponent_stream(stream_key)
    if publication_base is None and not traditional_family:
        ledger_metrics = frozenset(
            REBOUND_TYPE_WIRE_NAMES if stream_key in _REBOUND_TYPE_TEAM_STREAMS else ASSIST_DERIVED_METRICS
        )
    # The one format every row of a traditional-opponent publication must
    # share.  A payload that mixes generations is not a readable publication.
    traditional_format: TraditionalOpponentFormat | None = None
    decoded = []
    for row in rows:
        for field in (
            "team_id",
            "team_tricode",
            "game_ids",
            "game_count",
            "per48",
        ):
            _required(row, field, stream_key=stream_key)
        if publication_base is None:
            for field in (
                "league_average",
                "population_sigma",
                "competition_rank",
                "counts",
                "team_minutes",
            ):
                _required(row, field, stream_key=stream_key)
            expected_row_keys = {
                "team_id",
                "team_tricode",
                "game_ids",
                "game_count",
                "per48",
                "league_average",
                "population_sigma",
                "competition_rank",
                "counts",
                "team_minutes",
            }
            if set(row) != expected_row_keys:
                raise PublicationPayloadError(f"{stream_key} publication row fields are not canonical")
        game_ids = row["game_ids"]
        if not isinstance(game_ids, (list, tuple)) or any(
            not isinstance(value, str) or not value.strip() for value in game_ids
        ):
            raise PublicationPayloadError(f"{stream_key} publication game_ids are invalid")
        per48 = _strict_mapping(row["per48"], field="per48", stream_key=stream_key)
        # NBA publication rows authoritatively carry per-48 values only.  The
        # three derived mappings remain accepted for compatibility, but are
        # never trusted by matchup assembly; it recomputes them from the exact
        # 30-team value set.
        average = (
            _strict_mapping(
                row["league_average"],
                field="league_average",
                stream_key=stream_key,
            )
            if "league_average" in row
            else {}
        )
        sigma = (
            _strict_mapping(
                row["population_sigma"],
                field="population_sigma",
                stream_key=stream_key,
            )
            if "population_sigma" in row
            else {}
        )
        ranks = (
            _strict_mapping(
                row["competition_rank"],
                field="competition_rank",
                stream_key=stream_key,
            )
            if "competition_rank" in row
            else {}
        )
        if ledger_metrics is not None or traditional_family:
            counts = _strict_mapping(row["counts"], field="counts", stream_key=stream_key)
            blocks = {
                "counts": counts,
                "per48": per48,
                "league_average": average,
                "population_sigma": sigma,
                "competition_rank": ranks,
            }
            if traditional_family:
                # The family module owns which taxonomies exist and what each
                # one must satisfy semantically; one row may not disagree with
                # the format the publication's first row established.
                try:
                    row_format = validate_traditional_opponent_team(blocks)
                except TraditionalOpponentFormatError as error:
                    raise PublicationPayloadError(
                        f"{stream_key} publication {error.reason}",
                        reason=error.reason,
                    ) from error
                if traditional_format is None:
                    traditional_format = row_format
                elif row_format is not traditional_format:
                    raise PublicationPayloadError(
                        f"{stream_key} publication mixes traditional-opponent formats"
                    )
            else:
                for values in blocks.values():
                    if frozenset(values) != ledger_metrics:
                        raise PublicationPayloadError(f"{stream_key} publication metric taxonomy mismatch")
            for key, value in counts.items():
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise PublicationPayloadError(f"{stream_key} publication counts.{key} is invalid")
                try:
                    numeric_value = float(value)
                except (TypeError, ValueError, OverflowError):
                    raise PublicationPayloadError(
                        f"{stream_key} publication counts.{key} is invalid"
                    ) from None
                integral = not (traditional_family and key in FRACTIONAL_COUNT_METRICS)
                if (
                    not isfinite(numeric_value)
                    or numeric_value < 0
                    or (integral and not numeric_value.is_integer())
                ):
                    raise PublicationPayloadError(f"{stream_key} publication counts.{key} is invalid")
            for key, value in per48.items():
                _strict_float(value, field=f"per48.{key}", stream_key=stream_key, minimum=0)
            for key, value in average.items():
                _strict_float(value, field=f"league_average.{key}", stream_key=stream_key, minimum=0)
            for key, value in sigma.items():
                _strict_float(value, field=f"population_sigma.{key}", stream_key=stream_key, minimum=0)
            for key, value in ranks.items():
                _strict_int(value, field=f"competition_rank.{key}", stream_key=stream_key, minimum=1)
            team_minutes = _strict_float(
                row["team_minutes"], field="team_minutes", stream_key=stream_key, minimum=0
            )
            if team_minutes <= 0:
                raise PublicationPayloadError(f"{stream_key} publication team_minutes is invalid")
        numeric = {
            key: _strict_float(value, field=f"per48.{key}", stream_key=stream_key, minimum=0)
            for key, value in per48.items()
        }
        avg_numeric = {
            key: _strict_float(value, field=f"league_average.{key}", stream_key=stream_key, minimum=0)
            for key, value in average.items()
        }
        sigma_numeric = {
            key: _strict_float(value, field=f"population_sigma.{key}", stream_key=stream_key, minimum=0)
            for key, value in sigma.items()
        }
        rank_numeric = {
            key: _strict_int(value, field=f"competition_rank.{key}", stream_key=stream_key, minimum=1)
            for key, value in ranks.items()
        }
        decoded.append(
            PublicationTeamWindowRow(
                team_id=_strict_int(row["team_id"], field="team_id", stream_key=stream_key, minimum=1),
                team_tricode=_strict_text(row["team_tricode"], field="team_tricode", stream_key=stream_key),
                game_ids=tuple(game_ids),
                game_count=_strict_int(
                    row["game_count"], field="game_count", stream_key=stream_key, minimum=1
                ),
                per48=numeric,
                league_average=avg_numeric,
                population_sigma=sigma_numeric,
                competition_rank=rank_numeric,
            )
        )
    if not decoded:
        raise PublicationPayloadError(f"{stream_key} publication is empty")
    if len({row.team_id for row in decoded}) != len(decoded):
        raise PublicationPayloadError(f"{stream_key} publication repeats a team")
    if any(row.game_count != len(row.game_ids) for row in decoded):
        raise PublicationPayloadError(f"{stream_key} publication game count is inconsistent")
    if publication_base is not None:
        try:
            validate_publication_rows(publication_base, tuple(decoded))
        except ValueError as exc:
            raise PublicationPayloadError(str(exc)) from exc
    return tuple(decoded)


def _decode_known_publication_payload(
    stream_key: str, payload: Any, *, season: str, retrieved_at: datetime
) -> tuple[Any, ...] | None:
    """Decode every governed public stream once at the read boundary."""

    diet_bases = _PLAYER_DIET_PUBLICATION_BASES
    if stream_key == "player_game_logs":
        return decode_player_game_logs(payload, season=season)
    if stream_key == "player_per36":
        return decode_player_per36(payload, season=season)
    if stream_key in _TEAM_WINDOW_STREAM_KEYS:
        return decode_team_window(payload, stream_key=stream_key)
    if stream_key in diet_bases:
        return decode_player_diet(
            payload,
            base=diet_bases[stream_key],
            retrieved_at=retrieved_at,
        )
    return None


def _validate_known_publication_payload(
    stream_key: str, payload: Any, *, season: str, retrieved_at: datetime
) -> None:
    """Validate a governed payload while preserving the old helper seam."""

    _decode_known_publication_payload(stream_key, payload, season=season, retrieved_at=retrieved_at)


#: The read status of a held candidate an Unpublished Season read serves.
CANDIDATE_STATUS = "candidate"

#: A read that serves facts: the live pointer's active or rollback version,
#: a stale-labelled one, a past season's retained version (#104), a
#: trailing family's previous-season version (crf04/statsplus#304), or a
#: selected Unpublished Season's held candidate (crf04/statsplus#330).
_SERVING_STATUSES = frozenset(
    {"active", "rollback", "stale", "retained", PRIOR_SEASON_STATUS, CANDIDATE_STATUS}
)

_PLAYER_LOGS = "player_game_logs"
_FAMILY_STREAM_KEYS = frozenset(key for rule in READINESS_RULES for key in rule.streams)
#: Reads that say a stream serves nothing from Publications at all, so its
#: family's state is decided by its other streams.
_NOT_PUBLISHED_REASONS = frozenset(
    {"stream_not_registered", "provider_window_unsupported", "publication_inactive"}
)


class SeasonMode(StrEnum):
    """How a capture reads its season."""

    PUBLISHED = "published"  # the live pointers
    RETAINED = "retained"  # an earlier season's pointer history (#104)
    UNPUBLISHED = "unpublished"  # the season after the Published Season, before its Cutover


class SeasonUnavailable(LookupError):
    """A selected season with nothing to read: not offered, never a silent default."""

    def __init__(self, season: str, *, published_season: str | None) -> None:
        self.season = season
        self.published_season = published_season
        super().__init__(f"season {season} is unavailable")


class SeasonCandidateChecks(Protocol):
    """The cutover's per-publication judgement of one held candidate."""

    def season_candidate_refusal(
        self,
        session: Session,
        stream: Any,
        candidate: Any,
        *,
        season: str,
        ledger_lineage: bool,
        readiness_rule: bool,
    ) -> str | None: ...

    def season_candidate_lineage_refusals(
        self, session: Session, candidates: Sequence[tuple[Any, Any]], *, as_created: bool = False
    ) -> dict[str, str | None]: ...


@dataclass(frozen=True, slots=True)
class PublicationRead:
    """One immutable stream read and its bounded provenance."""

    stream_key: str
    publication_id: str | None
    season: str | None
    cutoff: str | None
    version: int | None
    status: str
    freshness: str
    age_seconds: int | None
    payload: Any | None
    source: str = "database"
    retrieved_at: datetime | None = None
    legacy_fallback_allowed: bool = False
    checksum: str | None = None
    fence: int | None = None
    unavailable_reason: str | None = None
    manifest_id: str | None = None
    event_catalog_publication_id: str | None = None
    event_catalog_checksum: str | None = None
    # Decoded immutable facts are captured with the pointer/version query.
    # Keeping them on the read object lets a request reuse the exact values
    # whose provenance it reports instead of decoding (or re-reading) a later
    # generation.
    decoded: tuple[Any, ...] | None = None
    # Player-log requests use an immutable normalized projection instead of
    # loading this publication's season-wide rendered payload.
    projection_ready: bool = False

    @property
    def available(self) -> bool:
        # A rollback pointer still names a known-good immutable publication.
        # Keep its rollback status visible to callers instead of treating the
        # safety action itself as data loss.  A cached decoded fact set is
        # just as available as the payload it was decoded from.
        return (
            self.payload is not None or self.projection_ready or self.decoded is not None
        ) and self.status in _SERVING_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "stream_key": self.stream_key,
            "publication_id": self.publication_id,
            "season": self.season,
            "coverage_cutoff": self.cutoff,
            "version": self.version,
            "status": self.status,
            "freshness": self.freshness,
            "age_seconds": self.age_seconds,
            "source": self.source,
            "legacy_fallback_allowed": self.legacy_fallback_allowed,
            "payload_checksum": self.checksum,
            "retrieved_at": (_utc(self.retrieved_at).isoformat() if self.retrieved_at is not None else None),
            "fence": self.fence,
            "unavailable_reason": self.unavailable_reason,
            "manifest_id": self.manifest_id,
            "event_catalog_publication_id": self.event_catalog_publication_id,
            "event_catalog_checksum": self.event_catalog_checksum,
        }


class _RetainedPointer(NamedTuple):
    """The pointer fields a retained read takes from its history row."""

    fence: int
    active_publication_id: str


class _SnapshotRow(NamedTuple):
    """One stream's captured generation: its pointer, version, and read shape."""

    stream: Any
    pointer: Any
    publication: Any
    projection_ready: bool = False
    payload_text: str | None = None
    history_season: str | None = None
    #: The season the ``player_game_logs`` pointer names, captured on a
    #: trailing family's row in the same statement.
    game_log_season: str | None = None


class _CaptureShape(NamedTuple):
    """How an Unpublished Season capture read each stream, to take it again as of a game."""

    projection_only_keys: frozenset[str]
    decoded_only_keys: frozenset[str]
    label_only_keys: frozenset[str]
    checksum_only_keys: frozenset[str]
    require_active: bool


@dataclass(frozen=True, slots=True)
class PublicationReadSnapshot:
    """One request-scoped publication generation.

    ``reads`` and their decoded facts are produced by one database
    transaction.  Consumers may pass this object through the Matchups
    assembly so facts and additive provenance cannot be torn by a pointer
    advance between repository calls.
    """

    season: str | None
    reads: Mapping[str, PublicationRead]
    generation: tuple[tuple[str, str | None, int | None, int | None], ...]
    #: ``(stream_key, history_id)`` per stream of a retained capture, ``None``
    #: where the season retains no Publication; empty for a live capture.
    retained_history: tuple[tuple[str, str | None], ...] = ()
    mode: SeasonMode = SeasonMode.PUBLISHED
    #: The season the ``player_game_logs`` pointer names, set by a capture of
    #: a named season; ``None`` for a Published Season capture.
    published_season: str | None = None
    #: Unpublished only: each stream kept off a candidate, with the reason.
    held_back: Mapping[str, str | None] = dataclass_field(default_factory=dict)
    #: An explicit selection only: the games per team (``TeamGames``) in each
    #: season a trailing read serves, the sample its ``trailing`` entry names.
    team_games: Mapping[str, Any] = dataclass_field(default_factory=dict)
    #: Unpublished only: the read shape, so ``snapshot_as_of`` can capture again.
    shape: _CaptureShape | None = None
    #: Set by ``snapshot_as_of``: the tip time of the game this capture reads
    #: as of, and the newest capture it was taken from, which still holds the
    #: game's own record.
    as_of: datetime | None = None
    latest: PublicationReadSnapshot | None = None

    def read(self, stream_key: str) -> PublicationRead:
        return self.reads.get(
            stream_key,
            PublicationRead(
                stream_key=stream_key,
                publication_id=None,
                season=self.season,
                cutoff=None,
                version=None,
                status="missing",
                freshness="missing",
                age_seconds=None,
                payload=None,
            ),
        )

    def metadata(self) -> dict[str, Any]:
        """Build coverage metadata without a second pointer query."""

        cutoff_states = {
            (
                read.cutoff
                if read.cutoff is not None and read.status in _SERVING_STATUSES
                else f"status:{read.status}"
            )
            for read in self.reads.values()
        }
        freshness_states = {f"{read.freshness}:{read.status}" for read in self.reads.values()}
        cutoffs = {read.cutoff for read in self.reads.values() if read.cutoff}
        return {
            "streams": {key: read.to_dict() for key, read in self.reads.items()},
            "mixed_cutoff": len(cutoff_states) > 1,
            "mixed_freshness": len(freshness_states) > 1,
            "coverage_cutoffs": sorted(cutoffs),
            "generation": [
                {
                    "stream_key": stream_key,
                    "publication_id": publication_id,
                    "fence": fence,
                    "version": version,
                }
                for stream_key, publication_id, fence, version in self.generation
            ],
        }


@dataclass(frozen=True, slots=True)
class ReadSeason:
    """The season one capture reads, decided inside the capture itself.

    With no ``requested`` season the capture reads the Published Season: the
    season of the active player-game-log publication it selects in the same
    statement; when that stream is unavailable, the season its pointer or
    pointer history last published, and only with no publication ever
    ``fallback``, so a season activation between discovering the season and
    capturing in it cannot split one request.  A reader scoped by
    ``for_season`` reads its selection instead.

    A ``requested`` season reads live when it is the Published Season and
    retained when it is earlier.  A later one reads as it always has (every
    stream ``window_not_ready``), except that a reader scoped to exactly that
    season reads it as an Unpublished Season.
    """

    fallback: str
    requested: str | None = None


@dataclass(frozen=True, slots=True)
class TeamGames:
    """Games per team behind an Unpublished Season's game logs: its sample."""

    min: int
    max: int


@dataclass(frozen=True, slots=True)
class SeasonChoice:
    """One season a request may select, and what each family would serve."""

    season: str
    mode: SeasonMode
    families: Mapping[str, Mapping[str, Any]]
    team_games: TeamGames | None = None

    def to_dict(self) -> dict[str, Any]:
        choice = {"season": self.season, "mode": str(self.mode), "families": dict(self.families)}
        if self.team_games is not None:
            choice["team_games"] = {"min": self.team_games.min, "max": self.team_games.max}
        return choice


def _family_states(
    reads: Mapping[str, PublicationRead], held_back: Mapping[str, str | None] | None = None
) -> dict[str, dict[str, Any]]:
    """Each Readiness Rule family's served season, ``state`` and ``reason``.

    ``state`` is ``serving`` (its own season), ``trailing`` (its previous
    season, ``prior_season``) or ``unavailable``.  A family is as far behind
    as its furthest-behind stream.  ``held_back`` names why an Unpublished
    Season read kept a stream off its candidate; otherwise the read decides:
    a trailing read has not met its Readiness Rule, an unopened window is
    ``window_not_ready``.  Streams that serve nothing from Publications
    (unregistered, disabled) do not count, and a family with no other stream
    is left out.
    """

    def entry(key: str, read: PublicationRead) -> dict[str, Any]:
        if read.status == PRIOR_SEASON_STATUS:
            state = {"served_season": read.season, "state": "trailing"}
            reason = "readiness_not_met"
        elif read.status in _SERVING_STATUSES:
            return {"served_season": read.season, "state": "serving"}
        else:
            state = {"served_season": None, "state": "unavailable"}
            reason = "window_not_ready" if read.unavailable_reason == "window_not_ready" else None
        if held_back is not None and key in held_back:
            reason = held_back[key]
        if reason is not None:
            state["reason"] = reason
        return state

    def behind(state: Mapping[str, Any]) -> int:
        return {"unavailable": 0, "trailing": 1}.get(state["state"], 2)

    families = {}
    for rule in READINESS_RULES:
        members = [
            entry(key, read)
            for key in sorted(rule.streams)
            if (read := reads.get(key)) is not None
            and not read.legacy_fallback_allowed
            and read.unavailable_reason not in _NOT_PUBLISHED_REASONS
        ]
        if members:
            families[rule.family] = min(members, key=behind)
    return families


def _held_back_reason(stream_key: str, *, held: bool) -> str | None:
    """Why an Unpublished Season read keeps ``stream_key`` off a candidate, in contract words."""

    family = getattr(readiness_rule(stream_key), "family", None)
    if family == "last_15":
        return "window_not_ready" if held else "season_not_composed"
    if held:
        # Refused by an integrity check, or held with a refused family member.
        return None
    return "upstream_missing" if family == "synergy" else "season_not_composed"


class DatabaseFirstPublicationReader:
    """Read active publication pointers without provider or legacy fallback."""

    #: ``snapshot`` accepts ``season=ReadSeason(...)``.
    captures_published_season = True

    #: Candidate judgements kept per process; each names an immutable row.  A
    #: past game's read judges each stream's versions before it as well.
    _CANDIDATE_CHECKS_KEPT = 1024

    #: A Diet or team-window stream's decoded facts stay valid for as long as
    #: the immutable publication row they name exists, so only the number of versions kept
    #: live per stream is bounded; an older one is worthless once the pointer
    #: names a newer one.
    _DIET_DECODE_CACHE_VERSIONS_PER_STREAM = 2

    def __init__(
        self,
        engine: Engine,
        *,
        clock: Callable[[], datetime] | None = None,
        freshness_seconds: Mapping[str, int] | None = None,
        season_candidates: SeasonCandidateChecks | None = None,
    ) -> None:
        self.engine = engine
        self._session = sessionmaker(bind=engine, expire_on_commit=False)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.freshness_seconds = dict(freshness_seconds or PUBLICATION_FRESHNESS_SECONDS)
        # (stream_key, publication_id, fence, version) -> decoded facts.
        self._diet_decode_cache: OrderedDict[tuple, tuple[Any, ...] | None] = OrderedDict()
        self._diet_decode_cache_lock = Lock()
        # (publication_id, checksum) of Event Catalogs whose payload matched.
        self._verified_catalog_payloads: set[tuple[str, str]] = set()
        # Without the cutover's checks no candidate is served.
        self._season_candidates = season_candidates
        # candidate publication_id -> the cutover's refusal reason, or None.
        self._candidate_refusals: OrderedDict[str, str | None] = OrderedDict()
        self._candidate_refusals_lock = Lock()
        self._selected_season: str | None = None

    @property
    def selected_season(self) -> str | None:
        """The season a request explicitly selected, when this reader is scoped to one."""

        return self._selected_season

    def for_season(self, season: str | None) -> DatabaseFirstPublicationReader:
        """This reader answering an explicit selection of ``season``.

        Every ``ReadSeason`` capture without its own ``requested`` season reads
        ``season``, and only a reader scoped this way serves an Unpublished
        Season's candidates.  The copy shares the engine and every cache.
        ``None`` returns this reader, so a request without a selection runs
        exactly the unscoped code path.
        """

        if season is None:
            return self
        scoped = copy(self)
        scoped._selected_season = season
        return scoped

    def read(
        self,
        stream_key: str,
        *,
        season: str | None = None,
        require_active: bool = True,
    ) -> PublicationRead:
        """Return one active last-good publication, including stale values.

        ``require_active`` is useful for rehearsal reads of an inactive
        candidate.  Public callers leave it at its safe default.
        """

        return self.read_many((stream_key,), season=season, require_active=require_active)[stream_key]

    def read_many(
        self,
        stream_keys: Iterable[str],
        *,
        season: str | None = None,
        require_active: bool = True,
        session: Session | None = None,
    ) -> dict[str, PublicationRead]:
        """Read all contributors from one database snapshot.

        Facts and their pointer/provenance labels must describe the same
        generation.  A single transaction prevents metadata from observing a
        pointer advance between two per-stream reads.
        """

        return dict(
            self.snapshot(
                stream_keys,
                season=season,
                require_active=require_active,
                session=session,
            ).reads
        )

    def snapshot(
        self,
        stream_keys: Iterable[str],
        *,
        season: str | ReadSeason | None = None,
        require_active: bool = True,
        projection_only_keys: frozenset[str] = frozenset(),
        decoded_only_keys: frozenset[str] = frozenset(),
        checksum_only_keys: frozenset[str] = frozenset(),
        session: Session | None = None,
    ) -> PublicationReadSnapshot:
        """Capture all requested pointers, payloads, and decoded facts once.

        ``projection_only_keys`` names the streams a caller reads through an
        indexed projection instead of the rendered payload, so one generation
        can mix payload-bearing and payload-less reads.

        ``decoded_only_keys`` names the streams a caller reads without the
        rendered payload at all: on a decode-cache hit the payload column is
        never selected, and the read serves the cached decoded facts alone.
        Every other call still loads and returns the payload.

        ``checksum_only_keys`` names the streams a caller reads for their
        labels alone: every check a full read runs, the payload's checksum
        included, except its decode.  The database hashes the stored payload,
        so no payload is read.
        """

        return self._snapshot(
            stream_keys,
            season=season,
            require_active=require_active,
            projection_only_keys=projection_only_keys,
            decoded_only_keys=decoded_only_keys,
            checksum_only_keys=checksum_only_keys,
            session=session,
        )

    def last_published_season(self, session: Session | None = None) -> str | None:
        """The season last published, whatever state its stream is in.

        The season of the publication the ``player_game_logs`` pointer names:
        a disabled stream, a failing authority check, or a correction that
        withdrew its content leave the pointer where it was, and a cutover
        revert moves it back, so a reverted 2026-27 cutover reads 2025-26.
        With no pointer publication, the newest pointer-history row: the
        latest one a rollback or correction has not revoked, else the latest
        of all, so corrections that revoked every row never hand the request
        to the calendar season.  ``None`` with neither (no publication ever).
        """

        with ExitStack() as stack:
            if session is None:
                session = stack.enter_context(self._session())
                stack.enter_context(session.begin())
            return session.scalar(
                select(PublicationVersion.season)
                .join(
                    PublicationPointer,
                    PublicationPointer.active_publication_id == PublicationVersion.publication_id,
                )
                .where(PublicationPointer.stream_key == "player_game_logs")
            ) or session.scalar(self._history_season().limit(1))

    @staticmethod
    def _history_season():
        """The ``player_game_logs`` pointer-history season to fall back to, first."""

        history = PublicationPointerHistory
        return (
            select(history.season)
            .where(history.stream_key == "player_game_logs")
            .order_by(history.revoked_at.is_not(None), history.fence.desc())
        )

    def generation(
        self,
        stream_keys: Iterable[str],
        *,
        season: str | None = None,
        session: Session | None = None,
    ) -> tuple[tuple[str, str | None, int | None, int | None], ...]:
        """Return one stream entry per key without any payload read.

        The entry shape is exactly ``PublicationReadSnapshot.generation``:
        ``(stream_key, publication_id, fence, version)`` per stream in sorted
        key order.  A pointer/keyed consumer -- the saved-Target backtest
        result cache (#279) -- asks this before deciding whether the full
        read is worth capturing at all, so it must never decode, verify, or
        even select a payload column, and it must label every state -- a
        missing pointer, a disabled stream, a season-mismatched publication,
        a rollback -- the same label ``snapshot()`` would give it.
        """

        keys = tuple(sorted(set(str(key) for key in stream_keys)))
        if not keys:
            return ()
        with ExitStack() as stack:
            if session is None:
                session = stack.enter_context(self._session())
                stack.enter_context(session.begin())
            # The same three-table join ``_snapshot`` runs, with the payload
            # column deferred: pointer, version label, and stream registry in
            # one statement, so the generation cannot mix two generations.
            rows = {
                stream.stream_key: (stream, pointer, publication)
                for stream, pointer, publication in session.execute(
                    select(PublicationStream, PublicationPointer, PublicationVersion)
                    .outerjoin(
                        PublicationPointer,
                        PublicationPointer.stream_key == PublicationStream.stream_key,
                    )
                    .outerjoin(
                        PublicationVersion,
                        PublicationVersion.publication_id == PublicationPointer.active_publication_id,
                    )
                    .where(PublicationStream.stream_key.in_(keys))
                    .options(defer(PublicationVersion.payload, raiseload=True))
                ).all()
            }
        return tuple(self._generation_entry(key, rows.get(key), season) for key in keys)

    @staticmethod
    def _generation_entry(
        stream_key: str, row: tuple | None, season: str | None
    ) -> tuple[str, str | None, int | None, int | None]:
        """Label one stream's generation the way ``_read_row`` would."""

        stream, pointer, publication = row or (None, None, None)
        if (
            stream is None
            or stream.publication_strategy == "never_schedule"
            or str(stream.freshness_rule) == "unavailable"
        ):
            return (stream_key, None, None, None)
        # A disabled stream reads as the legacy fallback the full read also
        # reports: no publication, the pointer's fence, no version.
        if not bool(stream.enabled):
            return (
                stream_key,
                None,
                pointer.fence if pointer is not None else None,
                None,
            )
        if pointer is None or not pointer.active_publication_id:
            return (stream_key, None, None, None)
        if publication is None:
            return (stream_key, None, None, None)
        if publication.status in {"active", "rollback"} and (season is None or publication.season == season):
            return (
                stream_key,
                publication.publication_id,
                int(pointer.fence),
                int(publication.version),
            )
        # Not active, or a season this read does not name: ``_read_row``
        # reports the retained immutable row's labels beside the refusal, so
        # the generation keeps them too.
        return (
            stream_key,
            publication.publication_id,
            pointer.fence,
            int(publication.version),
        )

    def snapshot_player_game_logs(
        self,
        *,
        season: str,
        require_active: bool = True,
    ) -> PublicationReadSnapshot:
        """Capture player-log provenance without selecting its large payload."""

        return self._snapshot(
            ("player_game_logs",),
            season=season,
            require_active=require_active,
            projection_only_keys=frozenset({"player_game_logs"}),
        )

    def retained_snapshot(
        self,
        stream_keys: Iterable[str],
        *,
        season: str,
        projection_only_keys: frozenset[str] = frozenset(),
        decoded_only_keys: frozenset[str] = frozenset(),
        label_only_keys: frozenset[str] = frozenset(),
        checksum_only_keys: frozenset[str] = frozenset(),
        session: Session | None = None,
    ) -> PublicationReadSnapshot:
        """Capture a past season from its retained Publications (#104).

        The live pointer names only the published season's version, so a past
        season reads each stream's latest pointer-history row for that season
        that a rollback or corrected evidence has not revoked, a restore has
        not retired, and pruning has not deleted.  Per-stream history rows are
        not one atomic capture; together they are the season's last retained
        Generation, fixed unless one of them is revoked.

        Each read is checked exactly as a live read is, then labelled
        ``retained``.  A stream with no such row reads ``missing`` with
        ``retained_publication_missing``.  ``generation`` keeps the live entry
        shape with the history row's fence: an entry equal to a live one names
        the same immutable version in the same season, so the decode and
        baseline caches keyed on it may be shared, while a live capture whose
        pointer has moved past the season names a different version.
        """

        keys = tuple(sorted(set(str(key) for key in stream_keys)))
        projection_keys = frozenset(projection_only_keys).intersection(keys)
        decoded_keys = frozenset(decoded_only_keys).intersection(keys)
        label_keys = frozenset(label_only_keys).intersection(keys)
        checksum_keys = frozenset(checksum_only_keys).intersection(keys)
        with ExitStack() as stack:
            if session is None:
                session = stack.enter_context(self._session())
                stack.enter_context(session.begin())
            rows = self._retained_rows(session, keys, season, projection_keys=projection_keys)
            matching = self._checksums_matching(
                session, (rows[key][2] for key in checksum_keys if key in rows)
            )
            now = _utc(self.clock())
            reads = {}
            for key in keys:
                if key not in rows:
                    reads[key] = self._missing(
                        key,
                        "missing",
                        reason="retained_publication_missing",
                        season=season,
                    )
                    continue
                history, stream, publication, projection_ready = rows[key]
                reads[key] = self._read_row(
                    key,
                    stream=stream,
                    pointer=_RetainedPointer(
                        fence=history.fence,
                        active_publication_id=history.publication_id,
                    ),
                    publication=publication,
                    projection_ready=projection_ready,
                    hydrate_payload=key not in projection_keys,
                    decoded_only=key in decoded_keys,
                    labels_only=key in label_keys or key in checksum_keys,
                    matching_checksums=matching if key in checksum_keys else None,
                    season=season,
                    require_active=True,
                    now=now,
                    session=session,
                    retained=True,
                )
            return PublicationReadSnapshot(
                season=season,
                reads=reads,
                generation=tuple(
                    (key, read.publication_id, read.fence, read.version)
                    for key, read in sorted(reads.items())
                ),
                retained_history=tuple(
                    (key, rows[key][0].history_id if key in rows else None) for key in keys
                ),
            )

    @staticmethod
    def _retained_rows(
        session: Session,
        keys: tuple[str, ...],
        season: str,
        *,
        projection_keys: Iterable[str],
    ) -> dict[str, tuple[Any, Any, Any, bool]]:
        """Select each stream's latest eligible history row for ``season``.

        ``{stream_key: (history, stream, publication, projection_ready)}``,
        the publication's payload deferred.  The inner join keeps a pruned
        publication's row from shadowing the season's latest one that still
        exists, as ``retained_game_rows`` does.
        """

        if not keys:
            return {}
        history = PublicationPointerHistory
        statement = (
            select(
                history,
                PublicationStream,
                PublicationVersion,
                exists(
                    select(PublicationPlayerGameLog.publication_id).where(
                        PublicationPlayerGameLog.publication_id == PublicationVersion.publication_id
                    )
                ).label("projection_ready"),
            )
            .join(
                PublicationVersion,
                PublicationVersion.publication_id == history.publication_id,
            )
            .join(
                PublicationStream,
                PublicationStream.stream_key == history.stream_key,
            )
            .where(
                history.stream_key.in_(keys),
                history.season == season,
                history.revoked_at.is_(None),
                history.retired_at.is_(None),
            )
            .order_by(history.stream_key, history.fence.desc())
            .options(defer(PublicationVersion.payload))
        )
        projected = frozenset(projection_keys)
        latest: dict[str, tuple[Any, Any, Any, bool]] = {}
        for row, stream, publication, projection_ready in session.execute(statement).all():
            latest.setdefault(
                row.stream_key,
                (
                    row,
                    stream,
                    publication,
                    row.stream_key in projected and bool(projection_ready),
                ),
            )
        return latest

    def _snapshot(
        self,
        stream_keys: Iterable[str],
        *,
        season: str | ReadSeason | None,
        require_active: bool,
        projection_only_keys: frozenset[str] = frozenset(),
        decoded_only_keys: frozenset[str] = frozenset(),
        label_only_keys: frozenset[str] = frozenset(),
        checksum_only_keys: frozenset[str] = frozenset(),
        session: Session | None = None,
    ) -> PublicationReadSnapshot:
        """Capture one immutable generation through its selected read shape.

        ``label_only_keys`` names streams read for their labels alone: every
        check up to the payload's runs, and no payload is selected.
        ``checksum_only_keys`` adds the payload's checksum, which the
        database computes (``snapshot``).
        """

        if isinstance(season, ReadSeason):
            named = season.requested if season.requested is not None else self._selected_season
            if named is not None:
                return self._named_season_snapshot(
                    stream_keys,
                    season=named,
                    require_active=require_active,
                    projection_only_keys=projection_only_keys,
                    decoded_only_keys=decoded_only_keys,
                    label_only_keys=label_only_keys,
                    checksum_only_keys=checksum_only_keys,
                    session=session,
                )
        published = season if isinstance(season, ReadSeason) else None
        if published is not None:
            # The season comes from this capture's own player-log pointer.
            requested = set(str(key) for key in stream_keys)
            if "player_game_logs" not in requested:
                projection_only_keys = frozenset(projection_only_keys) | {"player_game_logs"}
            stream_keys = requested | {"player_game_logs"}
            season = published.fallback
        keys = tuple(sorted(set(str(key) for key in stream_keys)))
        if not keys:
            return PublicationReadSnapshot(season, {}, ())
        projection_keys = frozenset(projection_only_keys).intersection(keys)
        decoded_keys = frozenset(decoded_only_keys).intersection(keys)
        label_keys = frozenset(label_only_keys).intersection(keys)
        checksum_keys = frozenset(checksum_only_keys).intersection(keys)
        narrowed_keys = projection_keys | decoded_keys | label_keys | checksum_keys
        with ExitStack() as stack:
            if session is None:
                session = stack.enter_context(self._session())
                stack.enter_context(session.begin())
            # Keep stream, pointer, and immutable version in one SELECT.  A
            # PostgreSQL READ COMMITTED transaction takes a fresh snapshot per
            # statement, so three sequential SELECTs could otherwise label a
            # fact with the pointer from a later generation.
            statement = (
                select(PublicationStream, PublicationPointer, PublicationVersion)
                .outerjoin(
                    PublicationPointer,
                    PublicationPointer.stream_key == PublicationStream.stream_key,
                )
                .outerjoin(
                    PublicationVersion,
                    PublicationVersion.publication_id == PublicationPointer.active_publication_id,
                )
                .where(PublicationStream.stream_key.in_(keys))
            )
            if published is not None:
                # A pointer that names no publication (corrections cleared it)
                # takes its season from the same statement's history, so the
                # season and every other stream share one snapshot.  Only that
                # row evaluates the subquery.
                statement = statement.add_columns(
                    case(
                        (
                            (PublicationStream.stream_key == "player_game_logs")
                            & PublicationPointer.active_publication_id.is_(None),
                            self._history_season().limit(1).scalar_subquery(),
                        ),
                        else_=null(),
                    ).label("history_season")
                )
            trailing_keys = sorted(
                key for key in keys if (rule := readiness_rule(key)) is not None and rule.trails
            )
            if trailing_keys:
                # Whether a trailing family serves its previous season depends
                # on the Published Season, so it is read in this statement too.
                logs_pointer = aliased(PublicationPointer)
                logs_version = aliased(PublicationVersion)
                statement = statement.add_columns(
                    case(
                        (
                            PublicationStream.stream_key.in_(trailing_keys),
                            select(logs_version.season)
                            .join(
                                logs_pointer,
                                logs_pointer.active_publication_id == logs_version.publication_id,
                            )
                            .where(logs_pointer.stream_key == "player_game_logs")
                            .scalar_subquery(),
                        ),
                        else_=null(),
                    ).label("game_log_season")
                )
            hydrated_keys = frozenset(keys) - narrowed_keys
            if narrowed_keys:
                statement = statement.options(defer(PublicationVersion.payload, raiseload=True))
                if projection_keys:
                    # Only a projection stream's row runs the probe: a row with
                    # no projection rows would scan the whole table to say so.
                    statement = statement.add_columns(
                        case(
                            (
                                PublicationVersion.stream_key.in_(sorted(projection_keys)),
                                exists(
                                    select(PublicationPlayerGameLog.publication_id).where(
                                        PublicationPlayerGameLog.publication_id
                                        == PublicationVersion.publication_id
                                    )
                                ),
                            ),
                            else_=false(),
                        ).label("projection_ready"),
                    )
                if hydrated_keys:
                    # One generation can mix payload-bearing and payload-less
                    # streams, so the large column is chosen per row instead of
                    # per statement.  CASE never evaluates the payload branch
                    # for a narrowed key, and the deferred mapped attribute
                    # stops a later attribute read from selecting it.
                    statement = statement.add_columns(
                        case(
                            (
                                PublicationVersion.stream_key.in_(sorted(hydrated_keys)),
                                PublicationVersion.payload,
                            ),
                            else_=null(),
                        ).label("payload_text")
                    )
                snapshot = {}
                for row in session.execute(statement).all():
                    snapshot[row[0].stream_key] = _SnapshotRow(
                        stream=row[0],
                        pointer=row[1],
                        publication=row[2],
                        projection_ready=(
                            bool(row.projection_ready)
                            if projection_keys and hasattr(row, "projection_ready")
                            else False
                        ),
                        payload_text=(
                            row.payload_text if hydrated_keys and hasattr(row, "payload_text") else None
                        ),
                        history_season=getattr(row, "history_season", None),
                        game_log_season=getattr(row, "game_log_season", None),
                    )
            else:
                snapshot = {
                    row[0].stream_key: _SnapshotRow(
                        row[0],
                        row[1],
                        row[2],
                        history_season=getattr(row, "history_season", None),
                        game_log_season=getattr(row, "game_log_season", None),
                    )
                    for row in session.execute(statement).all()
                }
            matching = self._checksums_matching(
                session, (snapshot[key].publication for key in checksum_keys if key in snapshot)
            )
            now = _utc(self.clock())
            missing = _SnapshotRow(None, None, None)
            if published is not None:
                row = snapshot.get("player_game_logs", missing)
                selected = self._read_row(
                    "player_game_logs",
                    stream=row.stream,
                    pointer=row.pointer,
                    publication=row.publication,
                    projection_ready=("player_game_logs" in projection_keys and row.projection_ready),
                    hydrate_payload="player_game_logs" not in projection_keys,
                    decoded_only="player_game_logs" in decoded_keys,
                    labels_only="player_game_logs" in label_keys | checksum_keys,
                    matching_checksums=matching if "player_game_logs" in checksum_keys else None,
                    payload_text=row.payload_text,
                    season=None,
                    require_active=require_active,
                    now=now,
                    session=session,
                )
                if selected.available and isinstance(selected.season, str):
                    season = selected.season
                elif row.publication is not None:
                    # Unavailable (stream disabled, authority refused): the
                    # pointer in this same statement still names its season.
                    season = row.publication.season
                else:
                    season = row.history_season or season
            # A trailing family serves its previous season only to a read in
            # the Published Season, the season the game-log pointer names.
            prior_season_served = season is not None and any(
                row.publication is not None
                and serves_prior_season(key, row.publication.season, season)
                and row.game_log_season == season
                for key, row in snapshot.items()
            )
            reads = {
                key: self._read_row(
                    key,
                    **{
                        "stream": snapshot.get(key, missing).stream,
                        "pointer": snapshot.get(key, missing).pointer,
                        "publication": snapshot.get(key, missing).publication,
                        "projection_ready": (
                            key in projection_keys and snapshot.get(key, missing).projection_ready
                        ),
                        "hydrate_payload": key not in projection_keys,
                        "decoded_only": key in decoded_keys,
                        "labels_only": key in label_keys or key in checksum_keys,
                        "matching_checksums": matching if key in checksum_keys else None,
                        "payload_text": snapshot.get(key, missing).payload_text,
                        "season": season,
                        "require_active": require_active,
                        "now": now,
                        "session": session,
                        "prior_season_served": prior_season_served,
                    },
                )
                for key in keys
            }
            return PublicationReadSnapshot(
                season=season,
                reads=reads,
                generation=tuple(
                    (
                        key,
                        read.publication_id,
                        read.fence,
                        read.version,
                    )
                    for key, read in sorted(reads.items())
                ),
            )

    def _named_season_snapshot(
        self,
        stream_keys: Iterable[str],
        *,
        season: str,
        require_active: bool,
        projection_only_keys: frozenset[str],
        decoded_only_keys: frozenset[str],
        label_only_keys: frozenset[str],
        checksum_only_keys: frozenset[str],
        session: Session | None,
    ) -> PublicationReadSnapshot:
        """Capture ``season`` by its relation to the Published Season.

        The Published Season (or, with no publication ever, any season) reads
        the live pointers; an earlier season its retained Publications; a
        later one reads as it always has, unless this reader is scoped to it,
        when exactly the next season reads as an Unpublished Season and any
        other is unavailable.  The season and every read come from one
        transaction, ``REPEATABLE READ`` on PostgreSQL when this capture opens it.
        """

        shape = {
            "projection_only_keys": projection_only_keys,
            "decoded_only_keys": decoded_only_keys,
            "label_only_keys": label_only_keys,
            "checksum_only_keys": checksum_only_keys,
        }
        with ExitStack() as stack:
            if session is None:
                session = self._consistent_session(stack)
            published = self.last_published_season(session)
            if published is not None and season < published:
                retained = self.retained_snapshot(stream_keys, season=season, session=session, **shape)
                captured = replace(retained, mode=SeasonMode.RETAINED, published_season=published)
            elif published is None or season == published or season != self._selected_season:
                live = self._snapshot(
                    stream_keys, season=season, require_active=require_active, session=session, **shape
                )
                captured = replace(live, published_season=published)
            elif season != next_season(published):
                raise SeasonUnavailable(season, published_season=published)
            else:
                captured = self._unpublished_snapshot(
                    stream_keys,
                    season=season,
                    published_season=published,
                    require_active=require_active,
                    session=session,
                    **shape,
                )
            if self._selected_season is None:
                return captured
            return self._with_team_games(session, captured)

    def _with_team_games(
        self, session: Session, captured: PublicationReadSnapshot
    ) -> PublicationReadSnapshot:
        """``captured`` with the games per team in each season its trailing reads serve."""

        trailing_seasons = {
            read.season for read in captured.reads.values() if read.status == PRIOR_SEASON_STATUS
        }
        return replace(
            captured,
            team_games={
                served: self._season_team_games(session, served) for served in sorted(trailing_seasons)
            },
        )

    def _season_team_games(self, session: Session, season: str) -> TeamGames:
        """The games per team in ``season``'s game logs: its live Publication, else its retained one."""

        live = session.execute(
            select(PublicationVersion.publication_id, PublicationVersion.season)
            .join(
                PublicationPointer,
                PublicationPointer.active_publication_id == PublicationVersion.publication_id,
            )
            .where(PublicationPointer.stream_key == _PLAYER_LOGS)
        ).first()
        if live is not None and live.season == season:
            return self._team_games(session, live.publication_id)
        retained = self._retained_rows(session, (_PLAYER_LOGS,), season, projection_keys=())
        history = retained.get(_PLAYER_LOGS)
        return self._team_games(session, None if history is None else history[0].publication_id)

    def _consistent_session(self, stack: ExitStack) -> Session:
        """A session whose statements all read one database snapshot."""

        session = stack.enter_context(self._session())
        stack.enter_context(session.begin())
        if self.engine.dialect.name == "postgresql":
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        return session

    def _unpublished_snapshot(
        self,
        stream_keys: Iterable[str],
        *,
        season: str,
        published_season: str,
        require_active: bool,
        projection_only_keys: frozenset[str],
        decoded_only_keys: frozenset[str],
        label_only_keys: frozenset[str],
        session: Session,
        checksum_only_keys: frozenset[str] = frozenset(),
        as_of: datetime | None = None,
    ) -> PublicationReadSnapshot:
        """Read the next season as if its Season Cutover had just run, whatever its sample.

        Each enabled stream whose live publication is of another season and
        which holds a candidate of ``season`` (the newest by cutoff, then
        version) would move, exactly the streams ``cutover_season`` moves.  A
        candidate serves, labelled ``candidate``, only if the cutover's own
        per-publication checks pass it: authority, checksum, decode and
        coverage of every governed game of all thirty teams.  Its family's
        Readiness Rule is not one of them: the reader selected the season, so
        a family serves its candidate however few games each team has played,
        and the season's ``TeamGames`` say how few (crf04/statsplus#386).  A
        coupled family moves as a unit.  Every other stream reads its live
        publication in ``season``, so a trailing family serves its previous
        season as ``prior_season`` and the rest read ``window_not_ready``, as
        after a real cutover, except that Last 15 also trails until its first
        window of ``season`` serves.  Cross-stream manifest
        equality is not required: live reads do not require it either.
        ``SeasonUnavailable`` when the game logs cannot move.

        ``as_of`` reads each stream as of a game that tipped then
        (``_unpublished_versions``); game logs with no version before it read
        ``window_not_ready``, as any stream that does not trail does after a
        cutover that had nothing to move.
        """

        requested = set(str(key) for key in stream_keys)
        projection_keys = set(projection_only_keys)
        if _PLAYER_LOGS not in requested:
            projection_keys.add(_PLAYER_LOGS)
        keys = tuple(sorted(requested | {_PLAYER_LOGS}))
        live, serving, held_back = self._unpublished_versions(session, keys, season=season, as_of=as_of)
        if _PLAYER_LOGS not in serving and as_of is None:
            raise SeasonUnavailable(season, published_season=published_season)
        logs_projected = _PLAYER_LOGS in serving and bool(
            session.scalar(
                select(
                    exists().where(
                        PublicationPlayerGameLog.publication_id == serving[_PLAYER_LOGS].publication_id
                    )
                )
            )
        )
        checksum_keys = frozenset(checksum_only_keys).intersection(keys)
        matching = self._checksums_matching(
            session,
            (
                serving[key] if key in serving else live.get(key, (None, None, None))[2]
                for key in checksum_keys
            ),
        )
        now = _utc(self.clock())
        reads = {
            key: self._unpublished_read(
                key,
                live=live,
                serving=serving,
                projection_ready=key == _PLAYER_LOGS and logs_projected,
                hydrate_payload=key not in projection_keys,
                decoded_only=key in decoded_only_keys,
                labels_only=key in label_only_keys or key in checksum_keys,
                matching_checksums=matching if key in checksum_keys else None,
                season=season,
                require_active=require_active,
                now=now,
                session=session,
            )
            for key in keys
        }
        return PublicationReadSnapshot(
            season=season,
            reads=reads,
            generation=tuple(
                (key, read.publication_id, read.fence, read.version) for key, read in sorted(reads.items())
            ),
            mode=SeasonMode.UNPUBLISHED,
            published_season=published_season,
            held_back=held_back,
            shape=_CaptureShape(
                frozenset(projection_keys),
                frozenset(decoded_only_keys),
                frozenset(label_only_keys),
                frozenset(checksum_only_keys),
                require_active,
            ),
            as_of=as_of,
        )

    def snapshot_as_of(
        self,
        snapshot: PublicationReadSnapshot,
        tip: datetime,
        *,
        session: Session | None = None,
    ) -> PublicationReadSnapshot:
        """``snapshot`` as a game that tipped at ``tip`` reads it (crf04/statsplus-backend#626).

        An Unpublished Season capture serves each stream's newest candidate,
        which may be cut after a game of an earlier slate day.  Such a game
        reads every stream as ``_unpublished_versions`` chooses as of its tip,
        in a capture of the same streams and shape whose ``latest`` is the
        newest one.  A game of today or later, and any other capture, reads
        ``snapshot`` itself.  ``session`` keeps the read on the request's own.
        """

        if snapshot.as_of == tip:
            return snapshot
        latest = snapshot.latest or snapshot
        today = slate_date_for_instant(_utc(self.clock()))
        if (
            latest.mode is not SeasonMode.UNPUBLISHED
            or latest.shape is None
            or slate_date_for_instant(_utc(tip)) >= today
        ):
            return latest
        with ExitStack() as stack:
            if session is None:
                session = self._consistent_session(stack)
            captured = self._unpublished_snapshot(
                latest.reads,
                season=latest.season,
                published_season=latest.published_season,
                require_active=latest.shape.require_active,
                projection_only_keys=latest.shape.projection_only_keys,
                decoded_only_keys=latest.shape.decoded_only_keys,
                label_only_keys=latest.shape.label_only_keys,
                checksum_only_keys=latest.shape.checksum_only_keys,
                session=session,
                as_of=_utc(tip),
            )
            return replace(self._with_team_games(session, captured), latest=latest)

    def _unpublished_versions(
        self, session: Session, keys: Iterable[str], *, season: str, as_of: datetime | None = None
    ) -> tuple[dict[str, tuple[Any, Any, Any]], dict[str, PublicationVersion], dict[str, str | None]]:
        """Which version of ``season`` each stream of an Unpublished Season read serves.

        ``(live, serving, held_back)``: each judged stream's live
        ``(stream, pointer, publication)``, the version each moving stream
        serves, and why each other judged stream serves none.  The judged
        streams are ``keys`` and their coupled family members.  An enabled
        stream whose live publication is of another season moves to the
        newest of its versions of ``season`` (by cutoff, then version) that the
        cutover's checks pass.  With no ``as_of`` that is its held candidate
        alone, exactly the version ``cutover_season`` would move, except that
        a game the ledger corrected after the candidate was created does not
        refuse it (crf04/statsplus#528): the next candidate records the
        correction.  As of a game's tip it is any candidate, or superseded
        version never withdrawn (``publication_withdrawn``), cut before the
        tip, judged on the ledger's current evidence: no newer candidate
        replaces a superseded version.  A coupled family moves as a unit.
        """

        keys = set(keys)
        judged = keys.union(*(family for family in COUPLED_PUBLICATION_STREAM_FAMILIES if set(family) & keys))
        live = {
            stream.stream_key: (stream, pointer, publication)
            for stream, pointer, publication in session.execute(
                select(PublicationStream, PublicationPointer, PublicationVersion)
                .outerjoin(PublicationPointer, PublicationPointer.stream_key == PublicationStream.stream_key)
                .outerjoin(
                    PublicationVersion,
                    PublicationVersion.publication_id == PublicationPointer.active_publication_id,
                )
                .where(PublicationStream.stream_key.in_(sorted(judged)))
                .options(defer(PublicationVersion.payload))
            ).all()
        }
        servable = PublicationVersion.status == "candidate"
        if as_of is not None:
            servable = or_(
                servable,
                and_(
                    PublicationVersion.status == "superseded",
                    ~publication_withdrawn(PublicationVersion.publication_id),
                ),
            )
        versions: dict[str, list[PublicationVersion]] = {}
        for version in session.scalars(
            select(PublicationVersion)
            .where(
                PublicationVersion.stream_key.in_(sorted(judged)),
                PublicationVersion.season == season,
                servable,
            )
            .order_by(
                PublicationVersion.stream_key,
                PublicationVersion.cutoff.desc(),
                PublicationVersion.version.desc(),
            )
            .options(defer(PublicationVersion.payload))
        ):
            if as_of is None and version.stream_key in versions:
                continue
            if as_of is not None and _utc(version.cutoff) >= as_of:
                continue
            versions.setdefault(version.stream_key, []).append(version)
        moving = {
            key: stream
            for key, (stream, _pointer, current) in live.items()
            if key in versions and bool(stream.enabled) and current is not None and current.season != season
        }
        chosen: dict[str, PublicationVersion] = {}
        untried = {key: iter(versions[key]) for key in moving}
        reasons: dict[str, list[str]] = {key: [] for key in moving}
        pending = sorted(moving)
        while pending:
            # Each pending stream's newest version its once-per-publication
            # checks pass, then the ledger lineage of all of them at once.
            passing: dict[str, PublicationVersion] = {}
            for key in pending:
                for version in untried[key]:
                    reason = self._candidate_refusal(session, moving[key], version, season=season)
                    if reason is None:
                        passing[key] = version
                        break
                    reasons[key].append(reason)
            lineage = (
                self._season_candidates.season_candidate_lineage_refusals(
                    session,
                    [(moving[key], version) for key, version in passing.items()],
                    as_created=as_of is None,
                )
                if passing
                else {}
            )
            pending = []
            for key, version in passing.items():
                reason = lineage[version.publication_id]
                if reason is None:
                    chosen[key] = version
                else:
                    reasons[key].append(reason)
                    pending.append(key)
        refused = {key: reasons[key][0] for key in moving if key not in chosen}
        left_behind = coupled_left_behind(moving, refused)
        serving = {key: version for key, version in chosen.items() if key not in left_behind}
        held_back = {key: _held_back_reason(key, held=key in moving) for key in judged if key not in serving}
        return live, serving, held_back

    def _unpublished_read(
        self,
        key: str,
        *,
        live: Mapping[str, tuple[Any, Any, Any]],
        serving: Mapping[str, PublicationVersion],
        projection_ready: bool = False,
        **shape: Any,
    ) -> PublicationRead:
        """``key``'s read in an Unpublished Season: its serving version, else its live publication."""

        stream, pointer, current = live.get(key, (None, None, None))
        if key in serving:
            version = serving[key]
            return self._read_row(
                key,
                stream=stream,
                pointer=_RetainedPointer(
                    fence=int(version.fence or 0), active_publication_id=version.publication_id
                ),
                publication=version,
                projection_ready=projection_ready,
                candidate=True,
                **shape,
            )
        return self._read_row(
            key,
            stream=stream,
            pointer=pointer,
            publication=current,
            prior_season_served=True,
            unpublished=True,
            **shape,
        )

    def _candidate_refusal(
        self, session: Session, stream: PublicationStream, candidate: PublicationVersion, *, season: str
    ) -> str | None:
        """The cutover's verdict on one candidate, without its Readiness Rule or ledger lineage.

        Every check but ledger lineage is judged once per publication; a
        ledger correction can withdraw a candidate's games at any time, so
        lineage is judged on every read (``_unpublished_versions``).
        """

        if self._season_candidates is None:
            return "publication_governance_unavailable"
        key = candidate.publication_id
        with self._candidate_refusals_lock:
            judged = key in self._candidate_refusals
            if judged:
                self._candidate_refusals.move_to_end(key)
                refusal = self._candidate_refusals[key]
        if not judged:
            refusal = self._season_candidates.season_candidate_refusal(
                session, stream, candidate, season=season, ledger_lineage=False, readiness_rule=False
            )
            with self._candidate_refusals_lock:
                self._candidate_refusals[key] = refusal
                while len(self._candidate_refusals) > self._CANDIDATE_CHECKS_KEPT:
                    self._candidate_refusals.popitem(last=False)
        return refusal

    def season_choices(self, listed: Iterable[str]) -> tuple[SeasonChoice, ...]:
        """Every season a request may select, newest first.

        ``listed`` are the seasons whose game logs read (``/seasons``); each
        is the Published Season or a retained one.  The season after the
        Published Season is added while its game-log candidate serves, with
        the games per team behind it.  Each choice names what each family
        would serve, from a labels-only read of every family stream.
        """

        keys = frozenset(_FAMILY_STREAM_KEYS)
        choices = []
        with ExitStack() as stack:
            session = self._consistent_session(stack)
            published = self.last_published_season(session)
            listed = list(listed)
            upcoming = next_season(published) if published is not None else None
            if upcoming is not None and upcoming not in listed:
                try:
                    unpublished = self._unpublished_snapshot(
                        keys,
                        season=upcoming,
                        published_season=published,
                        require_active=True,
                        projection_only_keys=frozenset(),
                        decoded_only_keys=frozenset(),
                        label_only_keys=keys,
                        session=session,
                    )
                except SeasonUnavailable:
                    pass
                else:
                    choices.append(
                        SeasonChoice(
                            upcoming,
                            SeasonMode.UNPUBLISHED,
                            _family_states(unpublished.reads, unpublished.held_back),
                            self._team_games(session, unpublished.read(_PLAYER_LOGS).publication_id),
                        )
                    )
            for season in listed:
                if season == published:
                    snapshot = self._snapshot(
                        keys, season=season, require_active=True, label_only_keys=keys, session=session
                    )
                    mode = SeasonMode.PUBLISHED
                else:
                    snapshot = self.retained_snapshot(
                        keys, season=season, label_only_keys=keys, session=session
                    )
                    mode = SeasonMode.RETAINED
                choices.append(SeasonChoice(season, mode, _family_states(snapshot.reads)))
        return tuple(choices)

    @staticmethod
    def _team_games(session: Session, publication_id: str | None) -> TeamGames:
        """Each team's games in one game-log publication, as its least and most."""

        projection = PublicationPlayerGameLog
        counts = dict(
            session.execute(
                select(projection.opponent_team_id, func.count(distinct(projection.game_id)))
                .where(projection.publication_id == publication_id)
                .group_by(projection.opponent_team_id)
            ).all()
        )
        games = [int(counts.get(team_id, 0)) for team_id in NBA_TEAM_ID_TO_TRICODE]
        return TeamGames(min=min(games), max=max(games))

    # Explicit verb alias for callers that prefer the read-side vocabulary.
    read_snapshot = snapshot

    def age_freshness(self, freshness_rule: str, retrieved_at: datetime) -> tuple[str, int]:
        """One publication's ``(freshness, age_seconds)`` as of this reader's clock.

        The same per-stream rule every snapshot read applies, for a read of a
        publication no pointer names any more (a season's retained one).
        """

        return self._age_freshness(freshness_rule, retrieved_at, now=_utc(self.clock()))

    def _age_freshness(
        self, freshness_rule: str, retrieved_at: datetime, *, now: datetime
    ) -> tuple[str, int]:
        age = max(0, int((now - _utc(retrieved_at)).total_seconds()))
        threshold = self.freshness_seconds.get(str(freshness_rule))
        return (
            "fresh" if threshold is not None and age <= threshold else "stale",
            age,
        )

    def _read_row(
        self,
        stream_key: str,
        *,
        stream: PublicationStream | None,
        pointer: PublicationPointer | None,
        publication: PublicationVersion | None,
        season: str | None,
        require_active: bool,
        now: datetime,
        session,
        projection_ready: bool = False,
        hydrate_payload: bool = True,
        decoded_only: bool = False,
        payload_text: str | None = None,
        retained: bool = False,
        prior_season_served: bool = False,
        unpublished: bool = False,
        candidate: bool = False,
        labels_only: bool = False,
        matching_checksums: frozenset[str] | None = None,
    ) -> PublicationRead:
        """Label one stream's captured version, serving it only when sound.

        ``retained`` reads a past season's version through its pointer-history
        row rather than the live pointer: a replaced version is no longer
        ``active``, but the unrevoked history row is its season's authority, so
        it serves labelled ``retained`` after every other check below.
        ``prior_season_served`` says ``season`` is the Published Season, so a
        trailing family's previous-season version serves as ``prior_season``;
        ``unpublished`` widens that to Last 15 for an Unpublished Season read.
        ``candidate`` reads a held candidate an Unpublished Season read moves,
        labelled ``candidate`` after every other check below.  ``labels_only``
        returns the served labels without reading the payload, refusing one
        whose ID is not among ``matching_checksums`` when the caller had the
        database verify them (``_checksums_matching``).
        """
        if stream is None:
            if stream_key == "synergy:l15":
                return self._missing(
                    stream_key,
                    "unavailable",
                    reason="provider_window_unsupported",
                )
            return self._missing(stream_key, "unavailable", reason="stream_not_registered")
        if stream.publication_strategy == "never_schedule" or str(stream.freshness_rule) == "unavailable":
            return self._missing(
                stream_key,
                "unavailable",
                reason="provider_window_unsupported",
            )
        if require_active and not bool(stream.enabled):
            if stream_key in NBA_PUBLICATION_STREAM_KEYS:
                return self._missing(
                    stream_key,
                    "unavailable",
                    reason="publication_inactive",
                    fence=pointer.fence if pointer else None,
                )
            return self._legacy_fallback(stream_key, fence=pointer.fence if pointer else None)
        if pointer is None or not pointer.active_publication_id:
            return self._missing(stream_key, "missing")
        if publication is None or (
            not retained and not candidate and publication.status not in {"active", "rollback"}
        ):
            return self._missing(
                stream_key,
                "missing",
                reason="publication_not_active" if publication is not None else None,
                fence=pointer.fence,
                publication_id=(publication.publication_id if publication is not None else None),
                season=(publication.season if publication is not None else None),
                cutoff=(_utc(publication.cutoff).isoformat() if publication is not None else None),
                version=(int(publication.version) if publication is not None else None),
                retrieved_at=(_utc(publication.created_at) if publication is not None else None),
                checksum=(publication.checksum if publication is not None else None),
            )
        served_status = (
            "retained"
            if retained
            else CANDIDATE_STATUS
            if candidate
            else "active"
            if publication.status == "active"
            else "rollback"
        )
        retrieved_at = _utc(publication.created_at)
        freshness, age = self._age_freshness(stream.freshness_rule, retrieved_at, now=now)
        if (
            prior_season_served
            and publication.season != season
            and not retained
            and serves_prior_season(stream_key, publication.season, season, unpublished=unpublished)
        ):
            # A trailing family keeps serving its previous season until its
            # Readiness Rule holds, labelled with that season.
            served_status = PRIOR_SEASON_STATUS
        elif season is not None and publication.season != season:
            # A stream still on an earlier season than the one being read is
            # waiting for its first composition in that season (an L15 window
            # after a season cutover); a later one is a true mismatch.
            return self._missing(
                stream_key,
                "missing",
                reason=("window_not_ready" if publication.season < season else "publication_season_mismatch"),
                fence=pointer.fence,
                publication_id=publication.publication_id,
                season=publication.season,
                cutoff=_utc(publication.cutoff).isoformat(),
                version=int(publication.version),
                retrieved_at=retrieved_at,
                checksum=publication.checksum,
                age_seconds=age,
            )
        if stream_key in NBA_PUBLICATION_STREAM_KEYS:
            try:
                verify_publication_authority(
                    session, publication, verified_payloads=self._verified_catalog_payloads
                )
            except PublicationGovernanceUnavailable:
                return self._missing(
                    stream_key,
                    "unavailable",
                    reason="publication_authority_invalid",
                    fence=pointer.fence,
                    publication_id=publication.publication_id,
                    season=publication.season,
                    cutoff=_utc(publication.cutoff).isoformat(),
                    version=int(publication.version),
                    retrieved_at=retrieved_at,
                    checksum=publication.checksum,
                    freshness=freshness,
                    age_seconds=age,
                    manifest_id=publication.manifest_id,
                    event_catalog_publication_id=(publication.event_catalog_publication_id),
                    event_catalog_checksum=publication.event_catalog_checksum,
                )
        if (
            labels_only
            and matching_checksums is not None
            and publication.publication_id not in matching_checksums
        ):
            return self._checksum_mismatch(
                stream_key, pointer, publication, freshness=freshness, age_seconds=age
            )
        if labels_only:
            return PublicationRead(
                stream_key=stream_key,
                publication_id=publication.publication_id,
                season=publication.season,
                cutoff=_utc(publication.cutoff).isoformat(),
                version=int(publication.version),
                status=served_status,
                freshness=freshness,
                age_seconds=age,
                payload=None,
                retrieved_at=retrieved_at,
                checksum=publication.checksum,
                fence=int(pointer.fence),
                manifest_id=publication.manifest_id,
                event_catalog_publication_id=publication.event_catalog_publication_id,
                event_catalog_checksum=publication.event_catalog_checksum,
            )
        if not hydrate_payload:
            # Projection rows, the active/rollback status, pointer fence, and
            # publication checksum metadata are written in the same activation
            # transaction.  The indexed read is bound to that exact immutable
            # publication ID; payload-consuming paths still recompute the
            # payload checksum below.
            if not projection_ready:
                # Labelled like every other refusal of an existing version,
                # so a caller can tell which season's Publication refused.
                return self._missing(
                    stream_key,
                    "unavailable",
                    reason="publication_projection_missing",
                    fence=pointer.fence,
                    publication_id=publication.publication_id,
                    season=publication.season,
                    cutoff=_utc(publication.cutoff).isoformat(),
                    version=int(publication.version),
                    retrieved_at=retrieved_at,
                    checksum=publication.checksum,
                    freshness=freshness,
                    age_seconds=age,
                )
            return PublicationRead(
                stream_key=stream_key,
                publication_id=publication.publication_id,
                season=publication.season,
                cutoff=_utc(publication.cutoff).isoformat(),
                version=int(publication.version),
                status=served_status,
                freshness=freshness,
                age_seconds=age,
                payload=None,
                retrieved_at=retrieved_at,
                checksum=publication.checksum,
                fence=int(pointer.fence),
                projection_ready=True,
                manifest_id=publication.manifest_id,
                event_catalog_publication_id=(publication.event_catalog_publication_id),
                event_catalog_checksum=publication.event_catalog_checksum,
            )
        # A decoded-only read defers the payload column of the shared
        # statement.  Availability, authority, season, and freshness checks
        # above ran on this read regardless; on a decode-cache hit the payload
        # is never selected, and the cached decode alone is served.  On a
        # miss, this row's payload is loaded with one targeted select so the
        # checks below verify its checksum, parse, decode, and store exactly
        # as for any other read.
        if decoded_only:
            decode_cache_key = (
                (
                    stream_key,
                    publication.publication_id,
                    int(pointer.fence),
                    int(publication.version),
                )
                if stream_key in _DECODE_CACHED_STREAM_KEYS
                else None
            )
            if decode_cache_key is not None:
                cached_decoded = self._diet_decoded(decode_cache_key)
                if cached_decoded is not None:
                    return PublicationRead(
                        stream_key=stream_key,
                        publication_id=publication.publication_id,
                        season=publication.season,
                        cutoff=_utc(publication.cutoff).isoformat(),
                        version=int(publication.version),
                        status=served_status,
                        freshness=freshness,
                        age_seconds=age,
                        payload=None,
                        retrieved_at=retrieved_at,
                        checksum=publication.checksum,
                        fence=int(pointer.fence),
                        decoded=cached_decoded,
                        manifest_id=publication.manifest_id,
                        event_catalog_publication_id=(publication.event_catalog_publication_id),
                        event_catalog_checksum=(publication.event_catalog_checksum),
                    )
            payload_text = session.scalar(
                select(PublicationVersion.payload).where(
                    PublicationVersion.publication_id == publication.publication_id
                )
            )
        # A mixed snapshot selects this stream's payload as its own column, so
        # the mapped attribute stays deferred for every row in that statement.
        if payload_text is None:
            payload_text = publication.payload
        if not publication_payload_matches_checksum(
            payload_text,
            publication.checksum,
        ):
            return self._checksum_mismatch(
                stream_key, pointer, publication, freshness=freshness, age_seconds=age
            )
        try:
            payload = json.loads(payload_text, object_pairs_hook=_reject_duplicate_json_keys)
        except (TypeError, ValueError, json.JSONDecodeError):
            # A corrupt rendered document must never make the read path fall
            # back to a provider or to a partial prior attempt.
            return self._missing(
                stream_key,
                "unavailable",
                reason="publication_payload_invalid",
                fence=pointer.fence,
                publication_id=publication.publication_id,
                season=publication.season,
                cutoff=_utc(publication.cutoff).isoformat(),
                version=int(publication.version),
                retrieved_at=retrieved_at,
                checksum=publication.checksum,
                freshness=freshness,
                age_seconds=age,
            )
        decode_cache_key = (
            (
                stream_key,
                publication.publication_id,
                int(pointer.fence),
                int(publication.version),
            )
            if stream_key in _DECODE_CACHED_STREAM_KEYS
            else None
        )
        cached_decoded = None if decode_cache_key is None else self._diet_decoded(decode_cache_key)
        if cached_decoded is not None:
            # The availability, authority, and checksum checks above all
            # ran again; only the decode they authorize is reused.
            decoded = cached_decoded
        else:
            try:
                decoded = _decode_known_publication_payload(
                    stream_key,
                    payload,
                    season=publication.season,
                    retrieved_at=retrieved_at,
                )
            except PublicationPayloadError as error:
                return self._missing(
                    stream_key,
                    "unavailable",
                    # A refusal the owning module gave a stable code keeps that
                    # code here.  "This deployment no longer reads that format" is
                    # a different operational fact from "these bytes are
                    # malformed", and every consumer reports what it was told.
                    reason=(getattr(error, "reason", None) or "publication_payload_invalid"),
                    fence=pointer.fence,
                    publication_id=publication.publication_id,
                    season=publication.season,
                    cutoff=_utc(publication.cutoff).isoformat(),
                    version=int(publication.version),
                    retrieved_at=retrieved_at,
                    checksum=publication.checksum,
                    freshness=freshness,
                    age_seconds=age,
                )
            if decode_cache_key is not None:
                self._store_diet_decoded(decode_cache_key, decoded)
        return PublicationRead(
            stream_key=stream_key,
            publication_id=publication.publication_id,
            season=publication.season,
            cutoff=_utc(publication.cutoff).isoformat(),
            version=int(publication.version),
            status=served_status,
            freshness=freshness,
            age_seconds=age,
            payload=payload,
            retrieved_at=retrieved_at,
            checksum=publication.checksum,
            fence=int(pointer.fence),
            decoded=decoded,
            manifest_id=publication.manifest_id,
            event_catalog_publication_id=(publication.event_catalog_publication_id),
            event_catalog_checksum=publication.event_catalog_checksum,
        )

    def _checksum_mismatch(
        self,
        stream_key: str,
        pointer: Any,
        publication: PublicationVersion,
        *,
        freshness: str,
        age_seconds: int,
    ) -> PublicationRead:
        return self._missing(
            stream_key,
            "unavailable",
            reason="publication_checksum_mismatch",
            fence=pointer.fence,
            publication_id=publication.publication_id,
            season=publication.season,
            cutoff=_utc(publication.cutoff).isoformat(),
            version=int(publication.version),
            retrieved_at=_utc(publication.created_at),
            checksum=publication.checksum,
            freshness=freshness,
            age_seconds=age_seconds,
        )

    def _checksums_matching(self, session: Session, publications: Iterable[Any]) -> frozenset[str]:
        """The IDs among ``publications`` whose stored payload hashes to its checksum.

        The database hashes each payload where it is stored, so a caller that
        reads labels refuses a corrupt Publication as a full read does
        without one payload crossing the wire.
        """

        ids = sorted({publication.publication_id for publication in publications if publication is not None})
        if not ids:
            return frozenset()
        payload = PublicationVersion.payload
        if self.engine.dialect.name == "postgresql":
            digest = func.encode(func.sha256(func.convert_to(payload, "UTF8")), "hex")
        else:
            # SQLite has no SHA-256; this connection hashes with the read path's own function.
            session.connection().connection.driver_connection.create_function(
                "publication_payload_checksum", 1, publication_payload_checksum, deterministic=True
            )
            digest = func.publication_payload_checksum(payload)
        return frozenset(
            session.scalars(
                select(PublicationVersion.publication_id).where(
                    PublicationVersion.publication_id.in_(ids), digest == PublicationVersion.checksum
                )
            )
        )

    def _diet_decoded(self, cache_key: tuple) -> tuple[Any, ...] | None:
        """Return the cached decode of one immutable Diet publication row."""

        with self._diet_decode_cache_lock:
            decoded = self._diet_decode_cache.get(cache_key)
            if decoded is not None:
                self._diet_decode_cache.move_to_end(cache_key)
            return decoded

    def _store_diet_decoded(
        self,
        cache_key: tuple,
        decoded: tuple[Any, ...] | None,
    ) -> None:
        """Cache one stream's decode and bound its versions, oldest first."""

        if decoded is None:
            return
        with self._diet_decode_cache_lock:
            self._diet_decode_cache[cache_key] = decoded
            self._diet_decode_cache.move_to_end(cache_key)
            keys_by_stream: dict[str, list[tuple]] = {}
            for key in self._diet_decode_cache:
                keys_by_stream.setdefault(key[0], []).append(key)
            limit = self._DIET_DECODE_CACHE_VERSIONS_PER_STREAM
            for keys in keys_by_stream.values():
                # keys are oldest-first in the OrderedDict already.
                for key in keys[: len(keys) - limit]:
                    self._diet_decode_cache.pop(key, None)

    def metadata(
        self,
        stream_keys: Iterable[str],
        *,
        season: str | None = None,
    ) -> dict[str, Any]:
        return self.snapshot(stream_keys, season=season).metadata()

    @staticmethod
    def _missing(
        stream_key: str,
        status: str,
        *,
        reason: str | None = None,
        fence: int | None = None,
        publication_id: str | None = None,
        season: str | None = None,
        cutoff: str | None = None,
        version: int | None = None,
        retrieved_at: datetime | None = None,
        checksum: str | None = None,
        freshness: str | None = None,
        age_seconds: int | None = None,
        manifest_id: str | None = None,
        event_catalog_publication_id: str | None = None,
        event_catalog_checksum: str | None = None,
    ) -> PublicationRead:
        # A failed or absent read is not a freshness observation.  The
        # publication timestamp describes the retained immutable row, not a
        # successful read of this surface, so never expose it as
        # ``retrieved_at`` for a missing/unavailable result.
        if status in {"missing", "unavailable"}:
            retrieved_at = None
        return PublicationRead(
            stream_key=stream_key,
            publication_id=publication_id,
            season=season,
            cutoff=cutoff,
            version=version,
            status=status,
            freshness=(freshness or ("missing" if status == "missing" else "unavailable")),
            age_seconds=age_seconds,
            payload=None,
            retrieved_at=retrieved_at,
            checksum=checksum,
            fence=fence,
            unavailable_reason=reason,
            manifest_id=manifest_id,
            event_catalog_publication_id=event_catalog_publication_id,
            event_catalog_checksum=event_catalog_checksum,
        )

    @staticmethod
    def _legacy_fallback(stream_key: str, *, fence: int | None = None) -> PublicationRead:
        return PublicationRead(
            stream_key=stream_key,
            publication_id=None,
            season=None,
            cutoff=None,
            version=None,
            status="inactive",
            freshness="legacy_fallback",
            age_seconds=None,
            payload=None,
            source="legacy_database",
            legacy_fallback_allowed=True,
            unavailable_reason=None,
            fence=fence,
        )


class DatabaseOnlyProviderGuard:
    """Test/assembly guard that fails on every provider attribute access."""

    def __init__(
        self,
        name: str = "provider",
        *,
        counter: list[int] | None = None,
    ) -> None:
        self.name = name
        self.counter = counter

    def __getattr__(self, operation: str) -> Any:
        if self.counter is not None:
            self.counter[0] += 1
        raise AssertionError(f"database-only Matchups read attempted {self.name}.{operation}")


class LegacyWriteFence:
    """Reject legacy writes once the corresponding stream is activated."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine

    def is_activated(self, stream_key: str, *, connection: Connection | None = None) -> bool:
        def read(bound: Connection) -> bool:
            row = bound.execute(
                select(PublicationStream.enabled)
                .where(PublicationStream.stream_key == stream_key)
                .with_for_update()
            ).scalar_one_or_none()
            if row is None:
                raise ControlPlaneError("legacy_write_fence_unavailable")
            return bool(row)

        if connection is not None:
            try:
                return read(connection)
            except SQLAlchemyError as error:
                raise ControlPlaneError("legacy_write_fence_unavailable") from error
        try:
            with self.engine.begin() as bound:
                return read(bound)
        except ControlPlaneError:
            raise
        except SQLAlchemyError as error:
            # A missing/partially migrated control plane must fail closed.  A
            # writer cannot infer that an absent row means it is safe to write.
            raise ControlPlaneError("legacy_write_fence_unavailable") from error

    def assert_writable(self, stream_key: str, *, connection: Connection | None = None) -> None:
        if self.is_activated(stream_key, connection=connection):
            raise ControlPlaneError(LEGACY_WRITE_FENCED)

    def guard(self, stream_key: str) -> Callable[[], None]:
        return lambda: self.assert_writable(stream_key)


class DatabaseFirstActivationService:
    """Convenience facade used by rehearsal and operator tooling."""

    def __init__(
        self,
        engine: Engine,
        *,
        clock: Callable[[], datetime] | None = None,
        l15_expectation_resolver=None,
    ) -> None:
        publication_options = {} if clock is None else {"clock": clock}
        publication_options["l15_expectation_resolver"] = l15_expectation_resolver
        self.publications = PublicationService(engine, **publication_options)
        self.reader = DatabaseFirstPublicationReader(engine, clock=clock)
        self.fence = LegacyWriteFence(engine)
        self.l15_expectation_resolver = l15_expectation_resolver

    def activate(self, stream_key: str, *, actor: str, reason: str, **kwargs: Any) -> Any:
        if not kwargs.get("candidate_publication_id"):
            raise ControlPlaneError("publication_candidate_required")
        if stream_key in NBA_PUBLICATION_STREAM_KEYS:
            season = kwargs.get("season")
            cutoff = kwargs.get("cutoff")
            if season is None or cutoff is None:
                raise ControlPlaneError("publication_governance_unavailable")
        return self.publications.activate_stream(
            stream_key,
            actor=actor,
            reason=reason,
            require_candidate=True,
            **kwargs,
        )

    def rollback(self, stream_key: str, *, reason: str, expected_fence: int | None = None) -> Any:
        return self.publications.rollback(stream_key, reason=reason, expected_fence=expected_fence)


# Friendly names for callers that use the packet vocabulary.
PublicationReadRouter = DatabaseFirstPublicationReader
DatabaseFirstMatchupsReader = DatabaseFirstPublicationReader
ProviderCallGuard = DatabaseOnlyProviderGuard
ActivationService = DatabaseFirstActivationService


__all__ = [
    "LEGACY_WRITE_FENCED",
    "PUBLICATION_FRESHNESS_SECONDS",
    "ActivationService",
    "DatabaseFirstActivationService",
    "DatabaseFirstMatchupsReader",
    "DatabaseFirstPublicationReader",
    "DatabaseOnlyProviderGuard",
    "LegacyWriteFence",
    "LegacyWriteFenceProtocol",
    "ProviderCallGuard",
    "PublicationPayloadError",
    "PublicationRead",
    "PublicationReadRouter",
    "PublicationReadSnapshot",
    "PublicationTeamWindowRow",
    "ReadSeason",
    "SeasonChoice",
    "SeasonMode",
    "SeasonUnavailable",
    "TeamGames",
    "decode_player_diet",
    "decode_player_game_logs",
    "decode_player_per36",
    "decode_team_window",
]
