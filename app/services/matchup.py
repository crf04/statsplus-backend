"""Compose the matchup response exclusively from durable governed seams."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from nba_api.stats.static import teams as static_nba_teams
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

from app.config.settings import MatchupScoreSettings, RuntimeSettings
from app.domain.freshness import (
    exact_age_seconds,
    exact_seconds,
    time_window_timedelta,
    within_max_age,
)
from app.domain.matchup_experience import (
    ATHLETE_CATALOG_SOURCE,
    CURRENT_MODE,
    GAME_LOG_SOURCE,
    HISTORICAL_MODE,
    PLAYER_POOL_SOURCE,
    ROTATION_SOURCE,
    UNSCHEDULED_MODE,
    experience_mode,
    is_historical_matchup,
    player_source,
)
from app.domain.nba_events import REGULAR_SEASON_TYPE, is_started_event, resolve_stored_event_classification
from app.domain.nba_teams import NBA_TEAM_ID_TO_TRICODE, NBA_TEAM_TRICODE_TO_ID
from app.domain.play_type_matchup import complete_play_type_shares, play_type_matchup
from app.domain.rebound_types import REBOUND_TYPE_WIRE_NAMES, REBOUND_TYPES_BASE
from app.domain.target_statistics import pbp_game_count
from app.domain.team_matchup_taxonomy import (
    DEFENSE_SHEET_BASES,
    IMPOSSIBLE_DEFENSE_SHEET_IDENTITIES,
    LEDGER_DEFENSE_SHEET_METRICS,
    SHOT_TYPE_DISPLAY_TO_STORED,
    SHOT_TYPE_SLICES,
    SHOT_TYPE_STORED_TO_DISPLAY,
    SHOT_ZONE_SLICES,
    THREE_POINT_SHOT_ZONES,
    TWO_POINT_SHOT_ZONES,
    defense_sheet_row_key,
    defense_sheet_row_label,
    defense_sheet_sort_key,
)
from app.domain.utc import assume_utc, parse_utc_iso
from app.errors import (
    InvalidInputError,
    ProviderUnavailableError,
    ResourceNotFoundError,
)
from app.services.athlete_resolver import CanonicalAthlete, catalog_athlete_matches
from app.services.database_first_activation import (
    DatabaseFirstPublicationReader,
    ReadSeason,
    SeasonUnavailable,
)
from app.services.game_lines import unavailable_game_line
from app.services.matchup_injuries import (
    MatchupInjuryResult,
    unavailable_injury_result,
)
from app.services.player_diet import (
    PLAYER_DIET_BASES,
    PLAYER_DIET_OPTIONAL_PUBLICATION_STREAM_KEYS,
    PLAYER_DIET_PUBLICATION_STREAM_KEYS,
    SHOT_VALUES,
    PlayerDietResult,
    StoredPlayerDietFact,
    shot_value_baseline_key,
    shot_value_share,
)
from app.services.player_game_log_repository import (
    PlayerGameLogReadFreshness,
    PlayerGameLogRecord,
    PlayerGameLogSyncStatus,
    PlayerSeasonLogSummary,
)
from app.services.player_game_log_values import player_game_log_focal_line
from app.services.player_pool import PlayerPool, PoolPlayer, PoolRead, SingleGamePlayerPoolReader
from app.services.posted_lines import line_labels, serialize_line_prices, serialize_lines
from app.services.publication_snapshot_calls import (
    accepts_keyword,
    call_with_read_scope,
)
from app.services.request_reads import request_read_scope
from app.services.research_season import (
    event_season,
    focal_game_read,
    game_capture,
    published_capture,
    refuse_evidence_after_game,
    research_season,
    season_context,
)
from app.services.response_provenance import provenance_block
from app.services.serving_season import snapshot_trailing
from app.services.slate_service import SlateService
from app.services.statistic_catalog import StatisticCatalog
from app.services.stats_freshness_repository import StatsFreshness
from app.services.team_matchup_query import (
    TEAM_MATCHUP_OPTIONAL_PUBLICATION_STREAM_KEYS,
    TEAM_MATCHUP_PUBLICATION_STREAM_KEYS,
    LeagueMatchupMetric,
    TeamMatchupMetric,
    TeamMatchupWindow,
)

EASTERN = ZoneInfo("America/New_York")
DEFENSE_BASES = DEFENSE_SHEET_BASES
#: Bases added after the contract was set: listed per Base in every
#: ``surfaces`` map, but outside the aggregate ``status`` and ``retrieved_at``
#: of ``freshness.player_diets`` and ``freshness.team_matchups`` and outside
#: the Defense Sheet section status.  A window or Diet that was ``fresh``
#: before the base existed stays ``fresh`` while the base is not yet stored
#: (crf04/statsplus#234: no existing field changes value).
_AGGREGATE_EXEMPT_BASES = frozenset({REBOUND_TYPES_BASE})
DEFENSIVE_COLUMNS = ("OPP_TOV", "OPP_STL", "OPP_BLK")
_REQUIRED_TRADITIONAL_IDENTITIES = frozenset((key, key) for key in DEFENSIVE_COLUMNS)
_WIRE_PRECISION = 6
_TWO_POINT_SHOT_ZONES = TWO_POINT_SHOT_ZONES
_THREE_POINT_SHOT_ZONES = THREE_POINT_SHOT_ZONES
_GOVERNED_SHOT_ZONES = frozenset(SHOT_ZONE_SLICES)
_SHOT_TYPE_DISPLAY_SLICES = dict(SHOT_TYPE_STORED_TO_DISPLAY)
_SHOT_TYPE_STORED_SLICES = dict(SHOT_TYPE_DISPLAY_TO_STORED)
_GOVERNED_SHOT_TYPES = frozenset(SHOT_TYPE_SLICES)
_STAT_MARKETS = {
    "PTS": ("PTS", "PA", "PR", "PRA"),
    "POSS": ("PTS",),
    "FGM": ("PTS", "FGM", "PA", "PR", "PRA"),
    "FGA": ("FGA", "FG2A", "FG3A"),
    "FG2M": ("PTS", "FGM", "FG2M", "PA", "PR", "PRA"),
    "FG2A": ("FGA", "FG2A"),
    "FG3M": ("3PM", "PTS", "FGM", "PA", "PR", "PRA"),
    "FG3A": ("FGA", "FG3A"),
    "Assists": ("AST", "PA", "RA", "PRA"),
    "Arc3Assists": ("AST", "PA", "RA", "PRA"),
    "Corner3Assists": ("AST", "PA", "RA", "PRA"),
    "AtRimAssists": ("AST", "PA", "RA", "PRA"),
    "ShortMidRangeAssists": ("AST", "PA", "RA", "PRA"),
    "LongMidRangeAssists": ("AST", "PA", "RA", "PRA"),
    "TOV": ("TOV",),
    "FTT": ("FTA", "FTM"),
    "OPP_TOV": ("TOV",),
    "OPP_REB": ("REB", "PR", "RA", "PRA"),
    "OPP_STL": ("STL", "STKS"),
    "OPP_BLK": ("BLK", "STKS"),
    "OPP_PTS": ("PTS", "PA", "PR", "PRA"),
    "OPP_AST": ("AST", "PA", "RA", "PRA"),
    "OPP_FGM": ("FGM",),
    "OPP_FGA": ("FGA",),
    "OPP_FG3M": ("3PM",),
    "OPP_FG3A": ("FG3A",),
    "OPP_FTM": ("FTM",),
    "OPP_FTA": ("FTA",),
    # Rebound Types rows are evidence for every market with a rebound part.
    **{wire: ("REB", "PR", "RA", "PRA") for wire in REBOUND_TYPE_WIRE_NAMES},
}
_COMBO_PARTS = {
    "PRA": ("PTS", "REB", "AST"),
    "PA": ("PTS", "AST"),
    "PR": ("PTS", "REB"),
    "RA": ("REB", "AST"),
}
#: The Traditional row each Stat Category reads as its ``traditional``
#: component: opponent allowed per 48 against the league average.
_TRADITIONAL_SCORE_COLUMNS = {
    "PTS": "OPP_PTS",
    "AST": "OPP_AST",
    "3PM": "OPP_FG3M",
    "FGM": "OPP_FGM",
    "FGA": "OPP_FGA",
    "FG3A": "OPP_FG3A",
    "FTM": "OPP_FTM",
    "FTA": "OPP_FTA",
    "REB": "OPP_REB",
    "TOV": "OPP_TOV",
    "STL": "OPP_STL",
    "BLK": "OPP_BLK",
}
#: Traditional rows a window may lack without degrading the Base.  Stored
#: legacy-provider windows, and ledger windows materialized before #407, hold
#: only the defensive columns and OPP_REB (none before OPP_REB existed), so
#: the missing rows' cells are empty and the scores reading them name the gap.
_OPTIONAL_TRADITIONAL_IDENTITIES = frozenset(
    (key, key) for key in LEDGER_DEFENSE_SHEET_METRICS["traditional"] if key not in DEFENSIVE_COLUMNS
)
_PRIMITIVE_SCORE_INPUTS = {
    "PTS": (
        ("play_types", {"PTS": 1.0}, None),
        ("shot_zones", {"FGM": 1.0}, None),
        ("shot_types", {"FG2M": 2.0, "FG3M": 3.0}, None),
    ),
    "FGA": (
        ("shot_zones", {"FGA": 1.0}, None),
        ("shot_types", {"FG2A": 1.0, "FG3A": 1.0}, None),
    ),
    "3PM": (
        ("shot_zones", {"FGM": 1.0}, _THREE_POINT_SHOT_ZONES),
        ("shot_types", {"FG3M": 1.0}, None),
    ),
    "FGM": (
        ("shot_zones", {"FGM": 1.0}, None),
        ("shot_types", {"FG2M": 1.0, "FG3M": 1.0}, None),
    ),
    "FG2M": (
        ("shot_zones", {"FGM": 1.0}, _TWO_POINT_SHOT_ZONES),
        ("shot_types", {"FG2M": 1.0}, None),
    ),
    "FG2A": (
        ("shot_zones", {"FGA": 1.0}, _TWO_POINT_SHOT_ZONES),
        ("shot_types", {"FG2A": 1.0}, None),
    ),
    "FG3A": (
        ("shot_zones", {"FGA": 1.0}, _THREE_POINT_SHOT_ZONES),
        ("shot_types", {"FG3A": 1.0}, None),
    ),
    "AST": (("assist_locations", None, None),),
}
#: Score inputs that blend in when present and are never required, like
#: ``rebound_types`` for REB: a Publication or Diet from before
#: crf04/statsplus#416 leaves the Blend Traditional alone and names no gap.
#: The play-type stat is weighed by the player's own turnovers (or free-throw
#: trips; Synergy has no makes) by play type, not his possessions.
_OPTIONAL_SCORE_INPUTS = {
    "TOV": (("play_types", {"TOV": 1.0}, None),),
    "FTA": (("play_types", {"FTT": 1.0}, None),),
    "FTM": (("play_types", {"FTT": 1.0}, None),),
}
_PLAY_TYPE_EVENT_COUNTS = {"TOV": "turnovers", "FTT": "free_throw_trips"}
# Markets that read both twos and threes (points, FGM, FGA) weigh a shot
# type's twos and threes by the player's own mix inside that shot type rather
# than the opponent's: his makes for the make markets, each scaled by the
# market's stat weight (so points weigh 2 and 3), his attempts for FGA.
# Single-stat markets have one stat and are unchanged.
_PLAYER_MIX_SHOT_STATS = {
    frozenset({"FG2M", "FG3M"}): "makes",
    frozenset({"FG2A", "FG3A"}): "attempts",
}
# Single-stat shooting markets weigh each shot type by the player's own count
# of that stat there rather than his share of all attempts, so his twos inside
# 10 ft never weigh on a three-point row (crf04/statsplus#436).  Makes fall back
# to attempts when he made none.
_OWN_SHOT_STAT_FIELDS = {
    frozenset({"FG3A"}): ("three_point_attempts",),
    frozenset({"FG2A"}): ("two_point_attempts",),
    frozenset({"FG3M"}): ("three_point_makes", "three_point_attempts"),
    frozenset({"FG2M"}): ("two_point_makes", "two_point_attempts"),
}
_ASSIST_LOCATION_SLICES = frozenset(
    {
        "Arc3Assists",
        "Corner3Assists",
        "AtRimAssists",
        "ShortMidRangeAssists",
        "LongMidRangeAssists",
    }
)
_DIET_SLICE_KEYS = {
    "shot_zones": _GOVERNED_SHOT_ZONES,
    "shot_types": frozenset(_SHOT_TYPE_STORED_SLICES),
    "assist_locations": _ASSIST_LOCATION_SLICES,
    REBOUND_TYPES_BASE: frozenset(REBOUND_TYPE_WIRE_NAMES),
}
# Provider shares are rounded rather than derived from the persisted volumes.
# Recorded/live 2025-26 observations span 0.998-1.002 for a full play-type
# partition and 0.900-1.001 for the three governed shot-type rows.
# Synergy publishes a player's play-type row only where the sample is large
# enough to rate, so a player's observed shares are a partial partition whose
# unobserved residual is neutral by construction. Below this coverage the
# component still computes, but the cell is marked thin.
_PLAY_TYPE_THIN_COVERAGE = 0.85
_DIET_SHARE_BOUNDS = {
    "shot_zones": (1.0 - 1e-6, 1.0 + 1e-6),
    "shot_types": (0.9, 1.01),
    "assist_locations": (1.0 - 1e-6, 1.0 + 1e-6),
    REBOUND_TYPES_BASE: (1.0 - 1e-6, 1.0 + 1e-6),
}

# The score contract's required Bases per governed Stat Category. A Base named
# here and absent from a window's computed components is a named missing input
# rather than a silent partial blend.
# rebound_types is an optional second REB component (see
# ``_rebound_score_window``): it blends in when stored and is never a required
# input, so its absence adds nothing to ``missing_inputs``.
_SCORE_INPUT_BASES = {
    market: (
        *(base for base, _weights, _slices in _PRIMITIVE_SCORE_INPUTS.get(market, ())),
        *(("traditional",) if market in _TRADITIONAL_SCORE_COLUMNS else ()),
    )
    for market in (*_PRIMITIVE_SCORE_INPUTS, *_TRADITIONAL_SCORE_COLUMNS)
}
_SCORE_INPUT_BASES["STKS"] = ("traditional",)
_SCORE_INPUT_BASES.update(
    {
        market: tuple(
            base for base in DEFENSE_BASES if any(base in _SCORE_INPUT_BASES[part] for part in parts)
        )
        for market, parts in _COMBO_PARTS.items()
    }
)
#: Categories whose score consumes the player's own stored Season rate.
_SEASON_RATE_MARKETS = frozenset({*_COMBO_PARTS, "STKS"})
#: Every Stat Category the backend can score from stored evidence.
_SCOREABLE_MARKETS = frozenset(_SCORE_INPUT_BASES)

_PUBLICATION_STREAM_KEYS = (
    "player_game_logs",
    "player_per36",
    "synergy:l15",
    *sorted(PLAYER_DIET_PUBLICATION_STREAM_KEYS),
    *sorted(frozenset().union(*TEAM_MATCHUP_PUBLICATION_STREAM_KEYS.values())),
    # Rebound Types (#234): optional, read by the Matchup alone.
    *sorted(PLAYER_DIET_OPTIONAL_PUBLICATION_STREAM_KEYS),
    *sorted(frozenset().union(*TEAM_MATCHUP_OPTIONAL_PUBLICATION_STREAM_KEYS.values())),
)
_PROJECTION_ONLY_STREAM_KEYS = frozenset({"player_game_logs"})
# Diet facts come from the reader's decode cache, so a cache hit never selects
# or parses the league-wide diet payloads.
_DECODED_ONLY_STREAM_KEYS = PLAYER_DIET_PUBLICATION_STREAM_KEYS | PLAYER_DIET_OPTIONAL_PUBLICATION_STREAM_KEYS
#: The streams one Matchup composes, and the narrowing it applies, for a
#: caller that captures one generation to share with another read (#253).
MATCHUP_PUBLICATION_STREAM_KEYS = _PUBLICATION_STREAM_KEYS
MATCHUP_PROJECTION_ONLY_STREAM_KEYS = _PROJECTION_ONLY_STREAM_KEYS
#: The player-row keys that describe one game, which an Unscheduled Matchup
#: has none of: a focal line, posted markets, and an injury badge.
_PER_GAME_PLAYER_KEYS = frozenset({"focal_game_line", "posted_markets", "injury_badge_ref"})
#: How an Unscheduled Matchup's team mode chose its players.
_TEAM_MODE_PARTICIPANTS_BASIS = {
    "source": ATHLETE_CATALOG_SOURCE,
    "context": "season_roster_with_player_diet",
}
#: "Use the service's own": the compose path resolves its snapshot and reads
#: its injuries itself unless a caller hands it either.
logger = logging.getLogger(__name__)

_OWN = object()
#: A Rotation Player (crf04/statsplus#459) played this many minutes for his
#: team in at least one of its last ``ROTATION_RECENT_GAMES`` games.
ROTATION_MIN_MINUTES = 10
ROTATION_RECENT_GAMES = 5
_GAME_LOG_STREAM_KEYS = ("player_game_logs",)
_NO_GAME_LOGS = object()


@dataclass
class MatchupComposeCache:
    """Per-request memo for per-game work that repeats within one generation.

    A Defense Sheet window depends only on the Publication generation and
    ``(season, window_games, as_of)``, and a Diet baseline population only on
    the generation -- neither depends on which game or which players a
    particular Matchup composition names.  Both are keyed by the generation,
    since past games of one request may read different ones
    (``MatchupService.game_snapshot``).  A caller composing many Matchups
    (Target resolution, #245) shares one cache instance across every
    ``get_matchup_from_snapshot`` call instead of re-reading the same
    league-wide window or rebuilding the same league-wide baselines once per
    game. The cache is created fresh per caller and is never shared across
    requests, so it needs no invalidation.
    """

    windows: dict[tuple[Any, str, int | None, date | None], TeamMatchupWindow | None] = field(
        default_factory=dict
    )
    diet_baselines: dict[Any, dict[tuple[str, str], Any]] = field(default_factory=dict)
    #: The Event Catalog's refresh row per schedule season: every game of a
    #: season reports the same schedule retrieval.
    schedule_refreshes: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    #: A game season's game-log capture, when it is not the evidence season:
    #: Rotation Players are read from it.
    game_season_logs: dict[str, Any] = field(default_factory=dict)


class EventCatalogReader(Protocol):
    def count_events(self, season: str) -> int: ...

    def get_event(self, season: str, nba_game_id: str) -> Mapping[str, Any] | None: ...

    def latest_final_scheduled_at(self, season: str) -> datetime | None: ...

    def get_freshness(self, season: str, *, now: datetime) -> Mapping[str, Any]: ...


class PlayerLogReader(Protocol):
    def get_player_summaries(
        self,
        season: str,
        player_ids: Sequence[int],
        *,
        publication_snapshot: Any | None = None,
    ) -> dict[int, PlayerSeasonLogSummary]: ...

    def get_read_freshness(
        self, season: str, *, publication_snapshot: Any | None = None
    ) -> PlayerGameLogReadFreshness: ...

    def list_game_rows(
        self,
        season: str,
        game_id: str,
        *,
        publication_snapshot: Any | None = None,
    ) -> Sequence[PlayerGameLogRecord]: ...

    def get_sync_status(self, season: str, game_id: str) -> PlayerGameLogSyncStatus | None: ...

    def list_team_recent_rows(
        self,
        season: str,
        team_id: int,
        *,
        before_date: date,
        games: int,
        publication_snapshot: Any | None = None,
    ) -> Sequence[PlayerGameLogRecord]: ...


class PlayerDietReader(Protocol):
    def get_for_players(
        self,
        season: str,
        player_ids: Sequence[int],
        *,
        publication_snapshot: Any | None = None,
    ) -> PlayerDietResult: ...


class TeamMatchupReader(Protocol):
    def get_latest_window(
        self,
        season: str,
        *,
        window_games: int | None = None,
        as_of: date | None = None,
        publication_snapshot: Any | None = None,
    ) -> TeamMatchupWindow | None: ...


class AthleteCatalogReader(Protocol):
    def get_catalog(
        self, season: str, *, active_only: bool = False, player_ids: Iterable[int] | None = None
    ) -> Sequence[Mapping[str, Any]]: ...


class StatsFreshnessReader(Protocol):
    def get(self) -> StatsFreshness: ...


class SportsbookBookLinesReader(Protocol):
    def book_lines(
        self, game_id: str, *, now: datetime, started: bool, connection: Connection | None = None
    ) -> Mapping[int, Mapping[str, Any]]: ...


class GameContextReader(Protocol):
    def read(self, game_id: str, *, connection: Connection | None = None) -> dict[str, Any]: ...


class MatchupInjuryReader(Protocol):
    def get_injuries(
        self,
        *,
        event: Mapping[str, Any],
        season: str,
        pool_players: Sequence[PoolPlayer],
        connection: Connection | None = None,
    ) -> MatchupInjuryResult: ...


_MetricIdentity = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class _Participant:
    """One rail row and the evidence that named it.

    A current-slate participant is a Player Pool entry or a Rotation Player;
    a Historical Matchup participant is one canonical game-log row, so its
    team identity is the identity recorded for that game rather than a
    current roster.
    """

    canonical_player_id: int
    name: str
    team_id: int | None
    tricode: str | None
    market_categories: tuple[str, ...]
    provenance: Mapping[str, tuple[str, ...]]
    source: str
    focal_game_line: dict[str, Any] | None = None
    lines: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    line_prices: Mapping[str, Mapping[str, Mapping[str, int | None]]] = field(default_factory=dict)
    priced_other_lines: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _WindowMetricIndex:
    league: Mapping[_MetricIdentity, LeagueMatchupMetric]
    teams: Mapping[int, Mapping[_MetricIdentity, TeamMatchupMetric]]

    @classmethod
    def build(cls, window: TeamMatchupWindow) -> _WindowMetricIndex:
        return cls(
            league={
                (metric.base, metric.slice_key, metric.stat_key): metric for metric in window.league_metrics
            },
            teams={
                team_id: {(metric.base, metric.slice_key, metric.stat_key): metric for metric in metrics}
                for team_id, metrics in window.team_metrics.items()
            },
        )


@dataclass(frozen=True, slots=True)
class _PlayerDiet:
    """One player's Season Diet facts, with each Base read for coverage once.

    Completeness is asked of a Base many times over one player -- once per
    Stat Category and window whose score consumes it, and once more for the
    Base's own thin verdict -- and the answer cannot change between those
    reads.  Computing it once with the facts it describes keeps the reads off
    the hot path and keeps every consumer looking at the same number.
    """

    facts: tuple[StoredPlayerDietFact, ...]
    by_base: Mapping[str, tuple[StoredPlayerDietFact, ...]]
    observed_shares: Mapping[str, float | None]

    @classmethod
    def build(
        cls,
        facts: Sequence[StoredPlayerDietFact],
        complete_diet: Callable[[str, Sequence[StoredPlayerDietFact]], float | None],
    ) -> _PlayerDiet:
        by_base = {base: tuple(fact for fact in facts if fact.base == base) for base in PLAYER_DIET_BASES}
        return cls(
            facts=tuple(facts),
            by_base=by_base,
            observed_shares={base: complete_diet(base, base_facts) for base, base_facts in by_base.items()},
        )


def slice_markets(base: str, slice_key: str, stat_key: str) -> tuple[str, ...]:
    """The Stat Categories whose Matchup Score reads one Defense Sheet row.

    The single mapping from a (Base, slice, stat) identity to the markets it
    is evidence for, combos included: a row feeding the PTS part of PRA, PR or
    PA lists that combo, as ``_combo_score_window`` builds those scores from
    their parts.  A shot zone's markets depend on the slice as well as the
    statistic -- only a three-point zone's makes bear on 3PM, and only a
    two-point zone's on FG2M -- so the zone cases are stated before the
    statistic table.  A shot type's derived overall makes and attempts rows
    (crf04/statsplus#454) are each read for their own market only.  Public so
    the mapping has one definition; the Defense Sheet payload is its only
    caller.
    """

    if base == "shot_types" and stat_key in ("FGM", "FGA"):
        return (stat_key,)
    if base == "shot_zones":
        if slice_key in _TWO_POINT_SHOT_ZONES:
            if stat_key == "FGA":
                return ("FGA", "FG2A")
            if stat_key == "FGM":
                return ("PTS", "FGM", "FG2M", "PA", "PR", "PRA")
        if slice_key in _THREE_POINT_SHOT_ZONES:
            if stat_key == "FGA":
                return ("FGA", "FG3A")
            if stat_key == "FGM":
                return ("PTS", "3PM", "FGM", "PA", "PR", "PRA")
    return _STAT_MARKETS.get(stat_key, ())


def observed_diet_share(base: str, facts: Sequence[StoredPlayerDietFact]) -> float | None:
    """Return the observed share sum of a complete Diet, else ``None``.

    A Base's own coverage, and the first leg of the thin rule below: ``None``
    means the stored Diet is not a usable partition of the Base at all.  It is
    module-level rather than private to the Matchup because every surface that
    has to ask "is this player's Diet for this Base thin" -- the Target
    backtest included -- has to read coverage the same way the Matchup does.
    """

    if not facts:
        return None
    if base == "play_types":
        shares = complete_play_type_shares((fact.slice_key, fact.share) for fact in facts)
        return None if shares is None else sum(shares.values())
    keys = [fact.slice_key for fact in facts]
    if len(keys) != len(set(keys)):
        return None
    if set(keys) != _DIET_SLICE_KEYS[base]:
        return None
    lower, upper = _DIET_SHARE_BOUNDS[base]
    share_sum = sum(fact.share for fact in facts)
    if not lower - 1e-12 <= share_sum <= upper + 1e-12:
        return None
    return share_sum


def diet_evidence_thin(
    *,
    base: str,
    observed_share: float | None,
    selected_facts: Sequence[StoredPlayerDietFact],
    summary: PlayerSeasonLogSummary | None,
    settings: MatchupScoreSettings,
) -> bool:
    """Whether a player's Diet evidence for one Base is too slight to lean on.

    The single statement of "thin" in the backend.  A Matchup Score cell marks
    itself thin with it, and every other surface that reports a thin Diet --
    Target resolution included -- reports the same verdict from here, so the
    two can never disagree about the same player.

    `selected_facts` is the evidence actually consumed: the whole Base for a
    whole-Base read, or the slices a score component restricted itself to.
    `observed_share` is the Base's own coverage, `None` when the stored Diet
    is not a usable partition of the Base at all -- which is thin by
    definition, since a score refuses to consume it.  Play types are thin
    below a coverage threshold as well: Synergy publishes a row only where the
    sample rates, so a partition that falls short describes less of the player
    than its shares appear to.  No evidence at all is thin too: an absent Base
    clears no floor.
    """

    return (
        observed_share is None
        or (base == "play_types" and observed_share < _PLAY_TYPE_THIN_COVERAGE)
        or any(fact.games_played < settings.min_games for fact in selected_facts)
        or sum(fact.volume / fact.games_played for fact in selected_facts)
        < settings.minimum_volume_per_game(base)
        or season_sample_thin(summary, settings)
    )


def season_sample_thin(
    summary: PlayerSeasonLogSummary | None,
    settings: MatchupScoreSettings,
    stat: str | None = None,
) -> bool:
    """Whether a player's season log is too short to lean on.

    The season-sample clause of the Diet thin rule, stated once so a season
    average (an Average Qualifier) is thin exactly when a Diet share is thin
    for want of games: no summary, no rate, or fewer games than the floor.
    A play-by-play ``stat`` counts only the games with play-by-play.
    """

    if summary is None or summary.season_rate is None or summary.season_rate.game_count < settings.min_games:
        return True
    pbp_games = None if stat is None else pbp_game_count(stat, summary.rate_rows)
    return pbp_games is not None and pbp_games < settings.min_games


def build_publication_metadata(
    metadata: Mapping[str, Any],
    publication_snapshot: Any,
    sources: Mapping[str, Mapping[str, Any]] | None,
    retained_reads: Sequence[Any] = (),
) -> dict[str, Any]:
    """The Matchup's ``provenance`` and ``coverage`` from one snapshot.

    Everything here depends on the capture (each stream's age and freshness
    label) rather than on the composed data, so a cache of composed Matchups
    rebuilds it per request from the current snapshot.
    """

    return {
        "provenance": {
            **metadata["streams"],
            **provenance_block(
                publication_snapshot,
                sources,
                also=[read.to_dict() for read in retained_reads],
            ),
        },
        "trailing": snapshot_trailing(publication_snapshot),
        "coverage": {
            "mixed_cutoff": bool(metadata["mixed_cutoff"]),
            "mixed_freshness": bool(metadata["mixed_freshness"]),
            "coverage_cutoffs": list(metadata["coverage_cutoffs"]),
            "source": "database",
        },
    }


#: The Serving Season keys a Base window state carries in
#: ``league.surface_availability``; freshness surfaces keep their own shape.
_SERVING_SEASON_STATE_KEYS = frozenset({"season", "window_games"})


def _as_of_season(season: str, publication_snapshot: Any) -> str:
    """``as_of.season``: the Published Season, which a capture of a selected season names."""

    published = getattr(publication_snapshot, "published_season", None)
    return published if isinstance(published, str) else season


class MatchupService:
    """Build one response without NBA/DFS calls or lazy pool refreshes."""

    def __init__(
        self,
        *,
        event_catalog: EventCatalogReader | None,
        player_pool: SingleGamePlayerPoolReader | None,
        player_logs: PlayerLogReader,
        player_diets: PlayerDietReader | None,
        team_matchups: TeamMatchupReader | None,
        stats_freshness: StatsFreshnessReader,
        settings: RuntimeSettings,
        statistic_catalog: StatisticCatalog | None = None,
        injuries: MatchupInjuryReader | None = None,
        clock: Callable[[], datetime] | None = None,
        database_only: bool = False,
        publication_reader: DatabaseFirstPublicationReader | None = None,
        engine: Engine | None = None,
        athlete_catalog: AthleteCatalogReader | None = None,
        sportsbook_reader: SportsbookBookLinesReader | None = None,
        game_context: GameContextReader | None = None,
    ) -> None:
        self.event_catalog = event_catalog
        # Each team's stored pace, ratings, results and rest before the game
        # (crf04/statsplus#466); read, never computed, per request.
        self.game_context = game_context
        # Sportsbook odds (#377) are reference data beside the DFS evidence:
        # never part of provenance, the pool, or Targets.
        self.sportsbook_reader = sportsbook_reader
        self.player_pool = player_pool
        self.player_logs = player_logs
        self.player_diets = player_diets
        self.team_matchups = team_matchups
        self.stats_freshness = stats_freshness
        self.settings = settings
        self.injuries = injuries
        # Names the players of an Unscheduled Matchup, which has no pool.
        self.athlete_catalog = athlete_catalog
        # Historical Stat Categories come from the governed Statistic Catalog
        # crossed with the score-input contract, never from a DFS archive.
        self._statistics = (
            {}
            if statistic_catalog is None
            else {
                statistic.market_category: statistic
                for statistic in statistic_catalog.statistics
                if statistic.market_category in _SCOREABLE_MARKETS
            }
        )
        self._historical_categories = tuple(sorted(self._statistics))
        # A recent game's stat line covers every posted market, scoreable or
        # not (FTA, FGM...), so the rail can chart whichever tab is open.
        self._line_statistics = (
            {}
            if statistic_catalog is None
            else {
                statistic.market_category: statistic
                for statistic in statistic_catalog.statistics
                if statistic.market_category is not None
            }
        )
        self.database_only = bool(database_only)
        self.publication_reader = publication_reader
        # One request checks out one connection for every read it composes;
        # without an engine each seam keeps opening its own.
        self._engine = engine
        self._clock = clock or (lambda: datetime.now(UTC))
        self._schedule_max_age = time_window_timedelta(
            settings.catalog.slate_schedule_max_age_hours,
            unit_seconds=3600,
            field="SLATE_SCHEDULE_MAX_AGE_HOURS",
        )

    def get_matchup(self, *, game_id: str) -> dict[str, Any]:
        """One game's Matchup, every read from one database snapshot on PostgreSQL.

        The compose never writes on that connection, so a composition or prune
        that commits after the capture cannot empty a later projection read.
        A service scoped to an explicit selection (``season_scoped``) adds
        ``season_context``.
        """

        refuse_evidence_after_game(self.publication_reader, event_season(self.settings, game_id, None))
        with request_read_scope(self._engine, repeatable_read=True) as (connection, session):
            return self._compose_matchup(game_id=game_id, connection=connection, session=session)

    def observed_now(self) -> datetime:
        """The clock a compose observes, for a cache keyed on the tip time."""

        return assume_utc(self._clock())

    def game_snapshot(
        self, publication_snapshot: Any, scheduled_at: str, *, session: Session | None = None
    ) -> Any:
        """``publication_snapshot`` as the game scheduled at ``scheduled_at`` reads it (``game_capture``)."""

        return game_capture(self.publication_reader, publication_snapshot, scheduled_at, session=session)

    def open_read_scope(self) -> AbstractContextManager[tuple[Connection | None, Session | None]]:
        """The repeatable-read ``(connection, session)`` a compose reads on when its caller has none."""

        return request_read_scope(self._engine, repeatable_read=True)

    def stats_freshness_block(self, season: str, *, connection: Connection | None = None) -> dict[str, Any]:
        """``freshness.stats`` as a compose reports it, without composing."""

        return self._stats_freshness(season, connection=connection)

    def retained_publication(self, season: str) -> Any:
        """The retained Publication an earlier season's game is composed from.

        ``(publication_id, fence, read)``, or ``None`` when the season retains
        none.  A cache of composed Matchups keys on it, and rebuilds the
        provenance from ``read``.
        """

        read = getattr(self.player_logs, "retained_season_read", None)
        if not callable(read):
            raise NotImplementedError("player logs cannot name a retained read")
        return call_with_read_scope(read, season)

    def get_matchup_from_snapshot(
        self,
        *,
        game_id: str,
        publication_snapshot: Any | None,
        injuries: MatchupInjuryReader | None,
        compose_cache: MatchupComposeCache | None = None,
        season: str | None = None,
        read_scope: tuple[Connection, Session] | None = None,
        stats_freshness: Mapping[str, Any] | None = None,
        pool_read: PoolRead | None = None,
    ) -> dict[str, Any]:
        """Compose one Matchup over a generation the caller already holds.

        The same document ``get_matchup`` serves, except that no snapshot is
        captured here -- the caller's is the whole read, so a response that
        pairs this Matchup with another read from the same generation cannot
        mix two -- and injuries are read through the caller's reader rather
        than the service's own, so a caller promising no provider call can
        hand in one that never refreshes. ``compose_cache`` is optional: a
        caller composing many games from the same snapshot may hand in one
        instance so the identical league-wide team window and Diet baseline
        reads are not repeated per game; omitting it keeps today's per-call
        behavior. ``season`` is the evidence season the caller captured the
        snapshot for, so the two cannot disagree; omitted, it is resolved here.
        ``read_scope`` is the caller's ``(connection, session)``, the one its
        snapshot was captured on; omitted, the compose opens its own.
        ``stats_freshness`` is the ``freshness.stats`` block the caller read
        for this request (``stats_freshness_block``); omitted, it is read here.
        ``pool_read`` is the request's read of its Slate's pool, from this
        service's own pool reader: a game it holds takes its event and pool
        from it instead of reading them again.
        """

        scope = nullcontext(read_scope) if read_scope is not None else self.open_read_scope()
        with scope as (connection, session):
            return self._compose_matchup(
                game_id=game_id,
                connection=connection,
                session=session,
                publication_snapshot=publication_snapshot,
                injuries=injuries,
                compose_cache=compose_cache,
                season=season,
                with_book_lines=False,
                stats_freshness=stats_freshness,
                pool_read=pool_read,
            )

    def get_unscheduled_matchup(
        self,
        *,
        opponent: str,
        player_id: int | None = None,
        player_name: str | None = None,
        player_team: str | None = None,
        team: str | None = None,
    ) -> dict[str, Any]:
        """Score a player, or a team's players, against one opponent.

        An Unscheduled Matchup (crf04/statsplus#95) has no Slate game: it
        reads the latest Defense Sheet windows and the season's Diets from
        one Publication snapshot and scores through the same player-row seam
        the game Matchup uses. Exactly one of ``player_id``, ``player_name``,
        or ``team`` names who is scored; the route enforces that.
        ``player_team`` narrows a ``player_name`` to one team's namesake.
        Every read comes from one database snapshot, as a game Matchup's does,
        and a service scoped to an explicit selection adds ``season_context``.
        """

        with request_read_scope(self._engine, repeatable_read=True) as (connection, session):
            return self._compose_unscheduled(
                opponent=opponent,
                player_id=player_id,
                player_name=player_name,
                player_team=player_team,
                team=team,
                connection=connection,
                session=session,
            )

    def _compose_unscheduled(
        self,
        *,
        opponent: str,
        player_id: int | None,
        player_name: str | None,
        player_team: str | None,
        team: str | None,
        connection: Connection | None,
        session: Session | None,
    ) -> dict[str, Any]:
        opponent_id = self._known_team_id(opponent)
        team_id = None if team is None else self._known_team_id(team)
        player_team_id = None if player_team is None else self._known_team_id(player_team)
        season, publication_snapshot = published_capture(
            self.settings,
            self.publication_reader,
            lambda season: self._publication_snapshot(season, session=session),
        )
        # One per-request memo, as a Target composing many games shares one.
        compose_cache = MatchupComposeCache()
        catalog = (
            ()
            if self.athlete_catalog is None
            else tuple(self.athlete_catalog.get_catalog(season, active_only=False))
        )
        if team_id is not None:
            athletes = tuple(
                CanonicalAthlete.from_row(row)
                for row in catalog
                if row.get("team_id") is not None and int(row["team_id"]) == team_id
            )
        elif player_name is not None:
            # Every namesake is a candidate until the Diet read below says
            # which of them could be scored.
            athletes = tuple(
                athlete
                for athlete in catalog_athlete_matches(catalog, player_name)
                if player_team_id is None or athlete.team_id == player_team_id
            )
        else:
            athletes = tuple(
                CanonicalAthlete.from_row(row) for row in catalog if int(row["player_id"]) == player_id
            )
        if team_id is None and not athletes:
            raise ResourceNotFoundError(
                "The requested player was not found.",
                public_details={"reason": "player_not_found"},
            )
        candidates = tuple(
            _Participant(
                canonical_player_id=athlete.player_id,
                name=athlete.display_name,
                team_id=athlete.team_id,
                tricode=(
                    None
                    if athlete.team_id is None
                    else NBA_TEAM_ID_TO_TRICODE.get(athlete.team_id, athlete.team_abbreviation)
                ),
                # With no Player Pool, every scoreable category is scored, as
                # a Historical Matchup already does.
                market_categories=self._historical_categories,
                provenance={},
                source=ATHLETE_CATALOG_SOURCE,
            )
            for athlete in athletes
        )
        diets = self._diets(
            season,
            candidates,
            publication_snapshot=publication_snapshot,
            connection=connection,
            baseline_cache=compose_cache.diet_baselines,
        )
        # Only a player with a stored season Diet can be scored.
        players = tuple(player for player in candidates if diets.players.get(player.canonical_player_id))
        if team_id is None and not players:
            raise ResourceNotFoundError(
                "The requested player has no current-season Player Diet.",
                public_details={"reason": "no_player_diet"},
            )
        if team_id is None and len(players) > 1:
            raise InvalidInputError(
                "The player_name matches more than one player; " "narrow it with player_team.",
                public_details={
                    "parameter": "player_name",
                    "parameters": ["player_name"],
                    "candidates": sorted(
                        ({"name": player.name, "team": player.tricode} for player in players),
                        key=lambda candidate: (
                            candidate["name"],
                            candidate["team"] or "",
                        ),
                    ),
                },
            )
        player_ids = tuple(player.canonical_player_id for player in players)
        summaries = call_with_read_scope(
            self.player_logs.get_player_summaries,
            season,
            player_ids,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )
        log_freshness = call_with_read_scope(
            self.player_logs.get_read_freshness,
            season,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )
        windows, metric_indexes = self._defense_windows(
            season,
            as_of=None,
            publication_snapshot=publication_snapshot,
            connection=connection,
            compose_cache=compose_cache,
        )
        team_ids = (opponent_id,) if team_id is None else (team_id, opponent_id)
        availability = self._surface_availability(windows, metric_indexes, team_ids)
        # The offseason is visible: once the configured season's own
        # publication governance proves it over, the latest windows are the
        # completed season's, and the sections say so.
        context = (
            "completed_season"
            if self.team_matchups is not None
            and call_with_read_scope(
                self.team_matchups.publication_season_is_complete,
                season,
                publication_snapshot=publication_snapshot,
            )
            else "latest"
        )
        sections = {
            "season_defense": self._defense_section(
                availability, "season", context=context, historical_reason=None
            ),
            "last_15_defense": self._defense_section(
                availability, "last_15", context=context, historical_reason=None
            ),
        }
        experience: dict[str, Any] = {
            "mode": UNSCHEDULED_MODE,
            "player_source": ATHLETE_CATALOG_SOURCE,
            "sections": sections,
        }
        if team_id is not None:
            experience["participants_basis"] = dict(_TEAM_MODE_PARTICIPANTS_BASIS)
        player_rows = self._players(
            players,
            summaries,
            diets,
            lambda _player: opponent_id,
            windows,
            metric_indexes,
            availability,
            {},
        )
        diet_freshness = self._diet_freshness(diets)
        context = season_context(self.publication_reader, publication_snapshot, lambda: season)
        return {
            **({} if context is None else {"season_context": context}),
            "experience": experience,
            "as_of": self._as_of(
                _as_of_season(season, publication_snapshot), windows, sections, diet_freshness
            ),
            "league": self._league(windows, metric_indexes, availability),
            "teams": [
                self._team(
                    self._team_identity(team_id),
                    team_id,
                    windows,
                    metric_indexes,
                    availability,
                )
                for team_id in team_ids
            ],
            "players": [
                {key: value for key, value in row.items() if key not in _PER_GAME_PLAYER_KEYS}
                for row in player_rows
            ],
            "freshness": {
                "stats": self._stats_freshness(season, connection=connection),
                "team_matchups": self._team_matchups_freshness(windows, availability),
                "player_diets": diet_freshness,
                "player_game_logs": self._timestamped_status(log_freshness),
            },
            **self._publication_metadata(season, publication_snapshot),
        }

    @staticmethod
    def _as_of(
        season: str,
        windows: Mapping[str, Any],
        sections: Mapping[str, Mapping[str, Any]],
        diet_freshness: Mapping[str, Any],
    ) -> dict[str, Any]:
        """The Published Season and the date each available input is as of."""

        return {
            "season": season,
            **{
                f"{name}_defense": (
                    windows[name].scope.as_of.isoformat()
                    if sections[f"{name}_defense"]["status"] == "available"
                    else None
                )
                for name in ("season", "last_15")
            },
            "player_diets": (
                None
                if diet_freshness["retrieved_at"] is None
                else parse_utc_iso(diet_freshness["retrieved_at"]).astimezone(EASTERN).date().isoformat()
            ),
        }

    @staticmethod
    def _known_team_id(tricode: str) -> int:
        team_id = NBA_TEAM_TRICODE_TO_ID.get(tricode)
        if team_id is None:
            raise ResourceNotFoundError(
                "The requested team was not found.",
                public_details={"reason": "team_not_found"},
            )
        return team_id

    @staticmethod
    def _team_identity(team_id: int) -> dict[str, str]:
        """The tricode and full name a game's Event Catalog row would carry."""

        team = static_nba_teams.find_team_name_by_id(team_id)
        return {
            "tricode": NBA_TEAM_ID_TO_TRICODE[team_id],
            "name": team["full_name"],
        }

    def _compose_matchup(
        self,
        *,
        game_id: str,
        connection: Connection | None,
        session: Session | None,
        publication_snapshot: Any = _OWN,
        injuries: Any = _OWN,
        compose_cache: MatchupComposeCache | None = None,
        season: str | None = None,
        with_book_lines: bool = True,
        stats_freshness: Mapping[str, Any] | None = None,
        pool_read: PoolRead | None = None,
    ) -> dict[str, Any]:
        # Evidence (logs, Diets, windows) is the published season's; the
        # game's own schedule facts (event, pool, injuries) are its season's,
        # so opening night composes before the new season publishes.
        if publication_snapshot is _OWN:
            # One capture decides the evidence season and holds its evidence.
            season, publication_snapshot = published_capture(
                self.settings,
                self.publication_reader,
                lambda season: self._publication_snapshot(season, session=session),
            )
        elif season is None:
            season = research_season(self.settings, self.publication_reader)
        schedule_season = event_season(self.settings, game_id, season)
        if pool_read is not None and (
            pool_read.season != schedule_season or game_id not in pool_read.game_ids
        ):
            pool_read = None
        observed_at = assume_utc(self._clock())
        event = self._event(
            schedule_season,
            game_id,
            connection=connection,
            held=None if pool_read is None else pool_read.event(game_id),
        )
        scheduled_at = parse_utc_iso(str(event["scheduled_at"]))
        publication_snapshot = game_capture(
            self.publication_reader, publication_snapshot, event["scheduled_at"], session=session
        )
        # A game read as of its tip finds its own box score only in the newest capture.
        latest = getattr(publication_snapshot, "latest", None)
        schedule_freshness = self._schedule_freshness(
            schedule_season,
            observed_at=observed_at,
            connection=connection,
            cache=None if compose_cache is None else compose_cache.schedule_refreshes,
        )

        pool = (
            pool_read.pool((game_id,))
            if pool_read is not None
            else None
            if self.player_pool is None
            else call_with_read_scope(
                self.player_pool.get_pool_for_game,
                season=schedule_season,
                game_id=game_id,
                connection=connection,
            )
        )
        if pool is None:
            pool = PlayerPool((), {}, PlayerPool.unavailable_freshness())
        team_ids = (int(event["away_team_id"]), int(event["home_team_id"]))
        pool_players = tuple(player for player in pool.players if player.team_id in team_ids)
        injury_result = self._injuries(
            event,
            schedule_season,
            pool_players,
            reader=self.injuries if injuries is _OWN else injuries,
            connection=connection,
        )
        # The backend declares the mode so no client ever infers it from tip
        # dates, empty arrays, or freshness markers.
        historical = is_historical_matchup(event, pool_players)
        retained_reads: tuple[Any, ...] = ()
        if historical:
            players, participants_section, retained_reads = self._historical_participants(
                schedule_season,
                game_id,
                team_ids,
                evidence_season=season,
                publication_snapshot=latest or publication_snapshot,
                connection=connection,
            )
            if latest is not None and players:
                retained_reads = (*retained_reads, latest.read("player_game_logs"))
        else:
            # A matched Out entry removes a targetable player; a game-log
            # participant already played, so injuries never remove one.
            players = tuple(
                _Participant(
                    canonical_player_id=player.canonical_player_id,
                    name=player.name,
                    team_id=player.team_id,
                    tricode=str(self._event_team(event, player.team_id)["tricode"]),
                    market_categories=player.market_categories,
                    provenance=player.provenance,
                    source=PLAYER_POOL_SOURCE,
                    lines=player.lines,
                    line_prices=player.line_prices,
                    priced_other_lines=player.priced_other_lines,
                )
                for player in pool_players
                if player.canonical_player_id not in injury_result.out_player_ids
            )
            players += self._rotation_participants(
                event,
                team_ids,
                pool_players,
                injury_result.out_player_ids,
                season=season,
                schedule_season=schedule_season,
                publication_snapshot=publication_snapshot,
                connection=connection,
                session=session,
                compose_cache=compose_cache,
            )
            participants_section = self._pool_participants_section(pool_players)
        player_ids = tuple(player.canonical_player_id for player in players)
        # One season-summary read feeds both the rail's display fields and
        # the Matchup Score inputs, in every mode. It is season-to-date
        # evidence in current mode; #47 made it the completed-season evidence
        # a Historical Matchup scores from too, focal game included, with
        # hindsight disclosed by label rather than by withholding an input.
        summaries = call_with_read_scope(
            self.player_logs.get_player_summaries,
            season,
            player_ids,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )
        log_freshness = call_with_read_scope(
            self.player_logs.get_read_freshness,
            season,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )
        diets = self._diets(
            season,
            players,
            publication_snapshot=publication_snapshot,
            connection=connection,
            baseline_cache=None if compose_cache is None else compose_cache.diet_baselines,
        )

        slate_date = self._event_date(event)
        team_as_of = slate_date if scheduled_at <= observed_at else None
        windows, metric_indexes = self._defense_windows(
            season,
            as_of=team_as_of,
            publication_snapshot=publication_snapshot,
            connection=connection,
            compose_cache=compose_cache,
        )
        availability = self._surface_availability(windows, metric_indexes, team_ids)
        # #47 supersedes the earlier focal-safe scoring rule: a Historical
        # Matchup scores from the same completed-season windows the Defense
        # Sheet displays, focal game included. Last-15 still has no
        # point-in-time snapshot, so it reports its own `team_defense:<base>`
        # gap in `missing_inputs` exactly as it always has.
        league = self._league(windows, metric_indexes, availability)
        teams = [
            self._team(
                self._event_team(event, team_id),
                team_id,
                windows,
                metric_indexes,
                availability,
            )
            for team_id in team_ids
        ]
        returned_counts = {
            team_id: sum(
                player.team_id == team_id for player in players if player.source == PLAYER_POOL_SOURCE
            )
            for team_id in team_ids
        }
        game = self._game(event)
        for side in ("away_team", "home_team"):
            game[side]["targetable_player_count"] = returned_counts[game[side]["team_id"]]

        injury_freshness = {
            "status": injury_result.block["status"],
            "retrieved_at": injury_result.block["retrieved_at"],
        }
        experience = self._experience(
            historical=historical,
            schedule_freshness=schedule_freshness,
            participants=participants_section,
            availability=availability,
            injury_block=injury_result.block,
        )
        diet_freshness = self._diet_freshness(diets)
        context = season_context(self.publication_reader, publication_snapshot, lambda: season)
        return {
            **({} if context is None else {"season_context": context}),
            "game": game,
            "experience": experience,
            "as_of": self._as_of(
                _as_of_season(season, publication_snapshot),
                windows,
                experience["sections"],
                diet_freshness,
            ),
            "league": league,
            "teams": teams,
            "players": self._players(
                players,
                summaries,
                diets,
                # The game names the opponent: whichever of its two teams
                # the player is not on.
                lambda player: next(team_id for team_id in team_ids if team_id != player.team_id),
                windows,
                metric_indexes,
                availability,
                {} if historical else injury_result.badge_refs,
                book_lines=(
                    {}
                    if historical or not with_book_lines
                    else self._book_lines(
                        game_id,
                        connection,
                        now=observed_at,
                        started=is_started_event(event, now=observed_at),
                    )
                ),
                historical=historical,
            ),
            "injuries": dict(injury_result.block),
            "game_context": self._game_context(game_id, connection),
            "freshness": {
                "schedule": schedule_freshness,
                "pool": dict(pool.freshness),
                "stats": (
                    self._stats_freshness(season, connection=connection)
                    if stats_freshness is None
                    else dict(stats_freshness)
                ),
                "team_matchups": self._team_matchups_freshness(windows, availability),
                "player_diets": diet_freshness,
                "player_game_logs": self._timestamped_status(log_freshness),
                "injuries": injury_freshness,
            },
            **self._publication_metadata(
                season,
                publication_snapshot,
                {
                    "schedule": schedule_freshness,
                    "pool": pool.freshness,
                    "injuries": injury_freshness,
                },
                retained_reads,
            ),
        }

    def _historical_participants(
        self,
        season: str,
        game_id: str,
        team_ids: Sequence[int],
        *,
        evidence_season: str | None = None,
        publication_snapshot=None,
        connection: Connection | None = None,
    ) -> tuple[tuple[_Participant, ...], dict[str, Any], tuple[Any, ...]]:
        """Name the players with a complete canonical row for this game.

        ``season`` is the game's own; ``evidence_season`` is the request's
        published season, which a past season's game no longer matches. The
        third value is the retained Publication read a past season's rows came
        from, empty when they came from the request's snapshot.
        """

        sync = call_with_read_scope(
            self.player_logs.get_sync_status,
            season,
            game_id,
            connection=connection,
        )
        if sync is None or sync.status != "complete":
            # Incomplete canonical logs remove only Participants; every other
            # section keeps reporting its own evidence.
            return (
                (),
                {
                    "status": "unavailable",
                    "source": "player_game_logs",
                    "context": None,
                    "unavailable_reason": "game_logs_incomplete",
                },
                (),
            )
        focal = focal_game_read(
            self.player_logs,
            season,
            game_id,
            evidence_season=evidence_season,
            publication_snapshot=publication_snapshot,
            connection=connection,
        )
        if focal is None:
            # A season other than the published one holds no row authority.
            return (
                (),
                {
                    "status": "unavailable",
                    "source": "player_game_logs",
                    "context": None,
                    "unavailable_reason": "game_logs_incomplete",
                },
                (),
            )
        rows, retained_read = focal
        retained_reads = () if retained_read is None else (retained_read,)
        participants = tuple(
            _Participant(
                canonical_player_id=int(record.player_id),
                name=record.player_name,
                # The game-time identity is authoritative: a later trade
                # cannot rewrite who a player suited up for that night.
                team_id=int(record.team_id),
                tricode=str(record.team_tricode),
                market_categories=self._historical_categories,
                provenance={},
                source=GAME_LOG_SOURCE,
                focal_game_line=player_game_log_focal_line(
                    record, self._historical_categories, self._statistics
                ),
            )
            for record in rows
            if int(record.team_id) in tuple(team_ids)
        )
        if not participants:
            return (
                (),
                {
                    "status": "unavailable",
                    "source": "player_game_logs",
                    "context": None,
                    "unavailable_reason": "no_game_log_rows",
                },
                retained_reads,
            )
        return (
            participants,
            {
                "status": "available",
                "source": "player_game_logs",
                "context": "completed_season",
                "unavailable_reason": None,
            },
            retained_reads,
        )

    def _rotation_participants(
        self,
        event: Mapping[str, Any],
        team_ids: Sequence[int],
        pool_players: Sequence[PoolPlayer],
        out_player_ids: frozenset[int],
        *,
        season: str,
        schedule_season: str,
        publication_snapshot: Any,
        connection: Connection | None,
        session: Session | None,
        compose_cache: MatchupComposeCache | None,
    ) -> tuple[_Participant, ...]:
        """The game's Rotation Players: no line, recent minutes (crf04/statsplus#459).

        A player outside the pool who played ``ROTATION_MIN_MINUTES`` for his
        team in one of its last ``ROTATION_RECENT_GAMES`` games before this
        one, whom the active Athlete Catalog places on that team, and who is
        not listed Out.  Only the game's own season's logs count, so a team's
        first game adds no one and a player traded to the team counts once he
        has played for it.
        """

        if self.athlete_catalog is None:
            return ()
        logs = self._game_season_logs(season, schedule_season, publication_snapshot, compose_cache, session)
        if logs is _NO_GAME_LOGS:
            return ()
        listed = {int(player.canonical_player_id) for player in pool_players} | out_player_ids
        before = self._event_date(event)
        played = {
            (int(row.player_id), team_id)
            for team_id in team_ids
            for row in call_with_read_scope(
                self.player_logs.list_team_recent_rows,
                schedule_season,
                team_id,
                before_date=before,
                games=ROTATION_RECENT_GAMES,
                publication_snapshot=logs,
                connection=connection,
            )
            # A publication holds Regular Season rows only; the legacy table
            # can also hold Playoffs rows.
            if row.season_type == REGULAR_SEASON_TYPE
            and row.minutes >= ROTATION_MIN_MINUTES
            and int(row.player_id) not in listed
        }
        if not played:
            return ()
        catalog = call_with_read_scope(
            self.athlete_catalog.get_catalog,
            schedule_season,
            active_only=True,
            player_ids=sorted({player_id for player_id, _team_id in played}),
            connection=connection,
        )
        athletes = (CanonicalAthlete.from_row(row) for row in catalog)
        return tuple(
            _Participant(
                canonical_player_id=athlete.player_id,
                name=athlete.display_name,
                team_id=athlete.team_id,
                tricode=str(self._event_team(event, athlete.team_id)["tricode"]),
                market_categories=(),
                provenance={},
                source=ROTATION_SOURCE,
            )
            for athlete in athletes
            if (athlete.player_id, athlete.team_id) in played
        )

    def _game_season_logs(
        self,
        season: str,
        schedule_season: str,
        publication_snapshot: Any,
        compose_cache: MatchupComposeCache | None,
        session: Session | None,
    ) -> Any:
        """The capture holding the game's own season's game logs.

        The evidence capture when the seasons agree.  Otherwise, while the
        game's season is still unpublished, a capture of that season alone, as
        a request selecting it would read it, on the request's own session so
        the capture and its projection read share one database snapshot;
        ``_NO_GAME_LOGS`` while that season is not offered at all.
        """

        if season == schedule_season or self.publication_reader is None:
            return publication_snapshot
        held = None if compose_cache is None else compose_cache.game_season_logs
        if held is not None and schedule_season in held:
            return held[schedule_season]
        try:
            capture = self.publication_reader.for_season(schedule_season).snapshot(
                _GAME_LOG_STREAM_KEYS,
                season=ReadSeason(schedule_season, requested=schedule_season),
                projection_only_keys=frozenset(_GAME_LOG_STREAM_KEYS),
                session=session,
            )
        except SeasonUnavailable:
            capture = _NO_GAME_LOGS
        if held is not None:
            held[schedule_season] = capture
        return capture

    @staticmethod
    def _pool_participants_section(
        pool_players: Sequence[PoolPlayer],
    ) -> dict[str, Any]:
        if not pool_players:
            return {
                "status": "unavailable",
                "source": "player_pool",
                "context": None,
                "unavailable_reason": "player_pool_unavailable",
            }
        return {
            "status": "available",
            "source": "player_pool",
            "context": "posted_markets",
            "unavailable_reason": None,
        }

    @classmethod
    def _experience(
        cls,
        *,
        historical: bool,
        schedule_freshness: Mapping[str, Any],
        participants: Mapping[str, Any],
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
        injury_block: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Declare the experience mode and each section's own evidence."""

        return {
            "mode": experience_mode(historical),
            "player_source": player_source(historical),
            "sections": {
                "schedule": cls._schedule_section(historical, schedule_freshness),
                "participants": dict(participants),
                "season_defense": cls._defense_section(
                    availability,
                    "season",
                    context="completed_season" if historical else "pregame",
                    historical_reason=None,
                ),
                "last_15_defense": cls._defense_section(
                    availability,
                    "last_15",
                    context="pregame",
                    historical_reason=("no_point_in_time_snapshot" if historical else None),
                ),
                "injuries": cls._injury_section(historical, injury_block),
            },
        }

    @staticmethod
    def _schedule_section(historical: bool, schedule_freshness: Mapping[str, Any]) -> dict[str, Any]:
        """Report the catalog that named this game, plus its collection time.

        A completed season's catalog is immutable evidence, so its collection
        age stays provenance rather than an operational warning; the separate
        ``freshness.schedule`` surface keeps its age-based status.
        """

        return {
            "status": "available",
            "source": "event_catalog",
            "context": ("completed_season_catalog" if historical else "current_season_catalog"),
            "unavailable_reason": None,
            "collected_at": schedule_freshness["retrieved_at"],
        }

    @staticmethod
    def _defense_section(
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
        window_name: str,
        *,
        context: str | None,
        historical_reason: str | None,
    ) -> dict[str, Any]:
        """Report a Defense Sheet window from its own Surface evidence.

        The window renders whenever any governed Base is available; the
        per-Base authority stays ``league.surface_availability``, which also
        names each Base's own season.  The section's ``season`` is the
        earliest of its available Bases', so a section with a trailing Base
        reads as trailing.  ``window_games`` stays ``null`` until
        crf04/statsplus-backend#548.
        """

        states = [
            availability[base][window_name] for base in DEFENSE_BASES if base not in _AGGREGATE_EXEMPT_BASES
        ]
        seasons = [state["season"] for state in states if state["status"] == "available"]
        if seasons:
            return {
                "status": "available",
                "source": "team_matchup_publication",
                "context": context,
                "unavailable_reason": None,
                "season": min(seasons),
                "window_games": None,
            }
        status = "unavailable" if any(state["status"] == "unavailable" for state in states) else "missing"
        reason = historical_reason or next(
            (state["unavailable_reason"] for state in states if state["unavailable_reason"]),
            "not_stored",
        )
        return {
            "status": status,
            "source": None,
            "context": None,
            "unavailable_reason": reason,
            "season": None,
            "window_games": None,
        }

    @staticmethod
    def _injury_section(historical: bool, injury_block: Mapping[str, Any]) -> dict[str, Any]:
        # The ``source`` literals below are the experience-section provenance
        # vocabulary the web decoder pins (``SECTION_PROVENANCE``).  The data
        # now comes from the NBA official report; renaming the literal is a
        # coordinated web change, so it stays until the decoder accepts it.
        if injury_block["status"] in {"fresh", "stale"}:
            # A stopped game only ever serves its retained pre-tip snapshot, so
            # available historical injury evidence is pregame by construction.
            return {
                "status": "available",
                "source": "rotowire",
                "context": "pregame" if historical else "current",
                "unavailable_reason": None,
            }
        if historical:
            # Current injury evidence is never projected backward onto a
            # completed game.
            return {
                "status": "unavailable",
                "source": None,
                "context": None,
                "unavailable_reason": "no_pregame_snapshot",
            }
        return {
            "status": "unavailable",
            "source": "rotowire",
            "context": "current",
            "unavailable_reason": injury_block["unavailable_reason"],
        }

    def _publication_snapshot(self, season: str, *, session: Session | None = None):
        if self.publication_reader is None:
            return None
        snapshot = getattr(self.publication_reader, "snapshot", None)
        if not callable(snapshot):
            snapshot = getattr(self.publication_reader, "read_snapshot", None)
        if not callable(snapshot):
            return None
        keyword = {}
        if accepts_keyword(snapshot, "projection_only_keys"):
            # The season-wide game-log payload is never needed here: the
            # summaries read resolves this game's players from the projection.
            keyword["projection_only_keys"] = _PROJECTION_ONLY_STREAM_KEYS
        if accepts_keyword(snapshot, "decoded_only_keys"):
            keyword["decoded_only_keys"] = _DECODED_ONLY_STREAM_KEYS
        if session is not None and accepts_keyword(snapshot, "session"):
            keyword["session"] = session
        return snapshot(_PUBLICATION_STREAM_KEYS, season=season, **keyword)

    def _publication_metadata(
        self,
        season: str,
        publication_snapshot=None,
        sources: Mapping[str, Mapping[str, Any]] | None = None,
        retained_reads: Sequence[Any] = (),
    ) -> dict[str, Any]:
        """Add the immutable reader's truthful, additive provenance.

        The stream-keyed map is the existing contract; the shared
        ``generation``/``sources`` block (crf04/statsplus#107) rides in the
        same object, built from the same snapshot plus any retained
        prior-season Publication a past game's participants were read from.
        """

        if publication_snapshot is not None:
            metadata = publication_snapshot.metadata()
        elif self.publication_reader is not None:
            metadata = self.publication_reader.metadata(
                _PUBLICATION_STREAM_KEYS,
                season=season,
            )
        else:
            # Legacy deployments without the activation table still expose a
            # truthful additive document based on their stored read seams.
            metadata = {
                "streams": {},
                "mixed_cutoff": False,
                "mixed_freshness": False,
                "coverage_cutoffs": [],
            }
        return build_publication_metadata(metadata, publication_snapshot, sources, retained_reads)

    @staticmethod
    def _injuries(
        event: Mapping[str, Any],
        season: str,
        pool_players: Sequence[PoolPlayer],
        *,
        reader: MatchupInjuryReader | None,
        connection: Connection | None,
    ) -> MatchupInjuryResult:
        if reader is not None:
            # Database-first applies to governed statistical facts.  Injury
            # Injury Reports read stored evidence only; the scheduled refresh
            # is the sole provider caller. Statistical activation does not
            # change the Injury Reports contract.
            return call_with_read_scope(
                reader.get_injuries,
                event=event,
                season=season,
                pool_players=pool_players,
                connection=connection,
            )
        return unavailable_injury_result("disabled")

    def _event(
        self,
        season: str,
        game_id: str,
        *,
        connection: Connection | None = None,
        held: Mapping[str, Any] | None = None,
    ) -> Mapping[str, Any]:
        """``held`` is the game's event as the caller already read it."""

        if self.event_catalog is None:
            raise ProviderUnavailableError("The matchup schedule is currently unavailable.")
        event = (
            held
            if held is not None
            else call_with_read_scope(self.event_catalog.get_event, season, game_id, connection=connection)
        )
        if event is not None:
            classification = resolve_stored_event_classification(
                game_id,
                str(event.get("classification", event.get("season_type", ""))),
            )
            if classification.kind != "Regular Season":
                raise ResourceNotFoundError("The requested matchup is outside the Regular Season window.")
            return event
        if call_with_read_scope(self.event_catalog.count_events, season, connection=connection) == 0:
            raise ProviderUnavailableError("The matchup schedule is currently unavailable.")
        raise ResourceNotFoundError("The requested matchup game was not found.")

    def _schedule_freshness(
        self,
        season: str,
        *,
        observed_at: datetime,
        connection: Connection | None = None,
        cache: dict[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """``cache`` holds each season's refresh row for a caller composing many games."""

        if self.event_catalog is None:
            return {"status": "missing", "retrieved_at": None}
        observed = None if cache is None else cache.get(season)
        if observed is None:
            observed = call_with_read_scope(
                self.event_catalog.get_freshness,
                season,
                now=observed_at,
                connection=connection,
            )
            if cache is not None:
                cache[season] = observed
        retrieved_at = observed.get("last_success_at")
        if retrieved_at is None:
            return {"status": "missing", "retrieved_at": None}
        retrieved = parse_utc_iso(str(retrieved_at))
        elapsed = max(observed_at - retrieved, timedelta(0))
        status = (
            "fresh"
            if within_max_age(
                exact_age_seconds(exact_seconds(elapsed), field="matchup schedule age"),
                exact_seconds(self._schedule_max_age),
            )
            else "stale"
        )
        return {"status": status, "retrieved_at": retrieved.isoformat()}

    def _team_window(
        self,
        season: str,
        *,
        window_games: int | None,
        as_of: date | None,
        publication_snapshot=None,
        connection: Connection | None = None,
        cache: dict[tuple[Any, str, int | None, date | None], TeamMatchupWindow | None] | None = None,
        governance=None,
    ) -> TeamMatchupWindow | None:
        """Read one Defense Sheet window.

        This is the shared window: `league` and `teams` display it, and #47
        made it the Matchup Score input too, in every mode. ``cache`` is an
        optional per-request memo keyed by the snapshot's generation and
        ``(season, window_games, as_of)``: a caller composing several games
        may pass the same dict to every call, so the second game sharing a
        window does not read it again.
        """

        if self.team_matchups is None:
            return None
        if cache is not None:
            # ``as_of=None`` reads the window as of today's Slate Date, so a
            # pending game shares the started games' read.
            key = (
                getattr(publication_snapshot, "generation", publication_snapshot),
                season,
                window_games,
                as_of or assume_utc(self._clock()).astimezone(EASTERN).date(),
            )
            if key in cache:
                return cache[key]
        window = call_with_read_scope(
            self.team_matchups.get_latest_window,
            season,
            window_games=window_games,
            as_of=as_of,
            publication_snapshot=publication_snapshot,
            connection=connection,
            **({} if governance is None else {"governance": governance}),
        )
        if cache is not None:
            cache[key] = window
        return window

    def _defense_windows(
        self,
        season: str,
        *,
        as_of: date | None,
        publication_snapshot=None,
        connection: Connection | None = None,
        compose_cache: MatchupComposeCache | None = None,
    ) -> tuple[
        dict[str, TeamMatchupWindow | None],
        dict[str, _WindowMetricIndex | None],
    ]:
        """Read the Season and Last-15 Defense Sheet windows and index them.

        ``as_of=None`` is the latest-window read an Unscheduled Matchup and a
        not-yet-started game both make.
        """

        cache = None if compose_cache is None else compose_cache.windows
        # Both windows are governed by the same manifests: one request-scoped
        # governance source reads each manifest once for the two.
        request_governance = getattr(self.team_matchups, "request_governance", None)
        governance = request_governance(connection) if callable(request_governance) else None
        windows = {
            name: self._team_window(
                season,
                window_games=window_games,
                as_of=as_of,
                publication_snapshot=publication_snapshot,
                connection=connection,
                cache=cache,
                governance=governance,
            )
            for name, window_games in (("season", None), ("last_15", 15))
        }
        metric_indexes = {
            name: None if not window else _WindowMetricIndex.build(window) for name, window in windows.items()
        }
        return windows, metric_indexes

    def _diets(
        self,
        season: str,
        players: Sequence[_Participant],
        *,
        publication_snapshot=None,
        connection: Connection | None = None,
        baseline_cache: dict[Any, dict[tuple[str, str], Any]] | None = None,
    ) -> PlayerDietResult:
        if self.player_diets is None:
            return PlayerDietResult(season, {}, ())
        extra_kwargs: dict[str, Any] = {}
        if baseline_cache is not None and accepts_keyword(
            self.player_diets.get_for_players, "baseline_cache"
        ):
            # League-wide Diet baselines depend only on the Publication
            # generation, not on which players this game requests, so a
            # caller composing many games from one generation shares one
            # cache instead of rebuilding them per game.
            extra_kwargs["baseline_cache"] = baseline_cache
        return call_with_read_scope(
            self.player_diets.get_for_players,
            season,
            tuple(player.canonical_player_id for player in players),
            publication_snapshot=publication_snapshot,
            connection=connection,
            **extra_kwargs,
        )

    @classmethod
    def _league(
        cls,
        windows: Mapping[str, TeamMatchupWindow | None],
        metric_indexes: Mapping[str, _WindowMetricIndex | None],
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> dict[str, Any]:
        identities = cls._metric_identities(metric_indexes)
        sheets = {base: [] for base in DEFENSE_BASES}
        for base, slice_key, stat_key in identities:
            sheets[base].append(
                {
                    "key": cls._metric_key(base, slice_key, stat_key),
                    **{
                        window_name: cls._league_window_value(
                            metric_indexes[window_name],
                            base,
                            slice_key,
                            stat_key,
                            availability[base][window_name],
                        )
                        for window_name, window in windows.items()
                    },
                }
            )
        return {
            "surface_availability": {
                base: {name: dict(value) for name, value in states.items()}
                for base, states in availability.items()
            },
            "defense_sheet": sheets,
            "defensive_columns": {
                key: {
                    window_name: cls._league_column_value(
                        metric_indexes[window_name],
                        key,
                        availability["traditional"][window_name],
                    )
                    for window_name, window in windows.items()
                }
                for key in DEFENSIVE_COLUMNS
            },
        }

    @classmethod
    def _team(
        cls,
        team: Mapping[str, Any],
        team_id: int,
        windows: Mapping[str, TeamMatchupWindow | None],
        metric_indexes: Mapping[str, _WindowMetricIndex | None],
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> dict[str, Any]:
        identities = cls._metric_identities(metric_indexes)
        sheets = {base: [] for base in DEFENSE_BASES}
        for base, slice_key, stat_key in identities:
            sheets[base].append(
                {
                    "key": cls._metric_key(base, slice_key, stat_key),
                    "label": cls._metric_label(base, slice_key, stat_key),
                    "markets": list(slice_markets(base, slice_key, stat_key)),
                    **{
                        window_name: cls._team_window_value(
                            metric_indexes[window_name],
                            team_id,
                            base,
                            slice_key,
                            stat_key,
                            availability[base][window_name],
                        )
                        for window_name, window in windows.items()
                    },
                }
            )
        return {
            "team_id": team_id,
            "tricode": str(team["tricode"]),
            "name": SlateService.team_name(team),
            "defense_sheet": sheets,
            "defensive_columns": {
                key: {
                    window_name: cls._team_column_value(
                        metric_indexes[window_name],
                        team_id,
                        key,
                        availability["traditional"][window_name],
                    )
                    for window_name, window in windows.items()
                }
                for key in DEFENSIVE_COLUMNS
            },
        }

    @classmethod
    def _diet_share(
        cls,
        share: float,
        baseline: Any,
        *,
        volume: float,
        games_played: int,
        volume_unit: str,
    ) -> dict[str, Any]:
        """One Diet share as the response states it, read against its league."""

        league_average_share = None if baseline is None else baseline.league_average_share
        sigma_deviation = None if baseline is None else baseline.sigma_deviation(share)
        return {
            "share": cls._number(share),
            "volume": cls._number(volume),
            "games_played": games_played,
            "volume_unit": volume_unit,
            "league_average_share": (
                None if league_average_share is None else cls._number(league_average_share)
            ),
            "sigma_deviation": (None if sigma_deviation is None else cls._number(sigma_deviation)),
        }

    def _players(
        self,
        players: Sequence[_Participant],
        summaries: Mapping[int, PlayerSeasonLogSummary],
        diets: PlayerDietResult,
        opponent_of: Callable[[_Participant], int],
        windows: Mapping[str, TeamMatchupWindow | None],
        metric_indexes: Mapping[str, _WindowMetricIndex | None],
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
        injury_badges: Mapping[int, str],
        book_lines: Mapping[int, Mapping[str, Any]] | None = None,
        *,
        historical: bool = False,
    ) -> list[dict[str, Any]]:
        """Compose every player row, scored against ``opponent_of(player)``.

        The one scoring seam both Matchup reads share: a game Matchup names
        each player's opponent from its two teams, an Unscheduled Matchup
        names the one requested opponent, and everything else -- Diet
        shares, thin verdicts, and every score window -- is computed here
        the same way for both.  A Historical Matchup's summary holds the
        focal game and the games after it, so ``historical`` withholds the
        rows' recent games and season averages.
        """

        rows = []
        for player in players:
            # One shared season-summary read feeds both the rail's display
            # fields and the Matchup Score inputs, in every mode; #47 made it
            # completed-season evidence -- focal game included -- in
            # historical mode specifically.
            summary = summaries.get(player.canonical_player_id)
            scoring = (
                None
                if summary is None or summary.season_rate is None
                else summary.season_rate.per_game.get("PTS")
            )
            diet_by_base = {base: [] for base in PLAYER_DIET_BASES}
            diet = _PlayerDiet.build(
                diets.players.get(player.canonical_player_id, ()),
                observed_diet_share,
            )
            # One whole-Base verdict per Base, from the same rule a score cell
            # marks itself thin with.  A score component states it only for the
            # slices that component consumed, and only where that market was
            # posted and its window available, so it cannot answer "is this
            # player's Diet for this Base thin" on its own.
            diet_thin = {
                base: diet_evidence_thin(
                    base=base,
                    observed_share=diet.observed_shares[base],
                    selected_facts=diet.by_base[base],
                    summary=summary,
                    settings=self.settings.matchup_scores,
                )
                for base in PLAYER_DIET_BASES
            }
            for fact in diet.facts:
                season = self._diet_share(
                    fact.share,
                    diets.baselines.get((fact.base, fact.slice_key)),
                    volume=fact.volume,
                    games_played=fact.games_played,
                    volume_unit=fact.volume_unit,
                )
                if fact.base == "shot_types":
                    # The shot type's twos and threes, each its own share of
                    # all his FGA, so a "Pull-up 3s" row reads his pull-up
                    # threes rather than all his pull-ups.
                    season["shot_values"] = (
                        None
                        if fact.shooting is None
                        else {
                            shot_value: self._diet_share(
                                shot_value_share(fact.shooting, shot_value),
                                diets.baselines.get(shot_value_baseline_key(fact.slice_key, shot_value)),
                                volume=(
                                    fact.shooting.two_point_attempts
                                    if shot_value == "2"
                                    else fact.shooting.three_point_attempts
                                ),
                                games_played=fact.games_played,
                                volume_unit=fact.volume_unit,
                            )
                            for shot_value in SHOT_VALUES
                        }
                    )
                diet_by_base[fact.base].append({"key": fact.slice_key, "season": season})
            scores = self._scores(
                player,
                summary,
                diet,
                opponent_of(player),
                windows,
                metric_indexes,
                availability,
            )
            season_rate = None if historical or summary is None else summary.season_rate
            line_markets = [market for market in player.market_categories if market in self._line_statistics]
            rows.append(
                {
                    "canonical_id": int(player.canonical_player_id),
                    "name": player.name,
                    "team_id": (None if player.team_id is None else int(player.team_id)),
                    "tricode": player.tricode,
                    "player_source": player.source,
                    "stat_categories": list(player.market_categories),
                    "focal_game_line": player.focal_game_line,
                    "posted_markets": (
                        [] if player.source == GAME_LOG_SOURCE else list(player.market_categories)
                    ),
                    "provenance": {
                        provider: list(categories)
                        for provider, categories in sorted(player.provenance.items())
                    },
                    "lines": serialize_lines(player.lines),
                    "line_prices": serialize_line_prices(player.line_prices),
                    "line_labels": line_labels(player.lines, player.line_prices, player.priced_other_lines),
                    "season_scoring": (None if scoring is None else self._number(scoring)),
                    # The rate's own Evidence-season rows, so the last five
                    # and the averages describe the games season_scoring does.
                    "last_five_games": (
                        []
                        if season_rate is None
                        else [
                            player_game_log_focal_line(record, line_markets, self._line_statistics)
                            for record in sorted(
                                summary.rate_rows,
                                key=lambda record: (record.game_date, record.game_id),
                            )[-5:]
                        ]
                    ),
                    "season_averages": (
                        {}
                        if season_rate is None
                        else {
                            market: self._number(season_rate.per_game[market])
                            for market in player.market_categories
                            if market in season_rate.per_game
                        }
                    ),
                    # Every market the rate his scores read counts, posted or
                    # not, so a Historical row has it too: the home ticker's
                    # volume floors read it (crf04/statsplus#514).
                    "season_per_game": (
                        {}
                        if summary is None or summary.season_rate is None
                        else {
                            market: self._number(value)
                            for market, value in sorted(summary.season_rate.per_game.items())
                        }
                    ),
                    "last_10_minutes": (
                        [] if summary is None else [self._number(value) for value in summary.last_ten_minutes]
                    ),
                    "diet_shares": diet_by_base,
                    "diet_thin": diet_thin,
                    "scores": scores,
                    "injury_badge_ref": injury_badges.get(player.canonical_player_id),
                    "book_lines": dict((book_lines or {}).get(player.canonical_player_id, {})),
                }
            )
        # Pool rows lead, so a reader that cuts the list drops Rotation
        # Players first.
        rows.sort(
            key=lambda row: (
                row["player_source"] == ROTATION_SOURCE,
                row["season_scoring"] is None,
                -(row["season_scoring"] or 0),
                row["canonical_id"],
            )
        )
        return rows

    def _book_lines(
        self, game_id: str, connection: Connection | None, *, now: datetime, started: bool
    ) -> Mapping[int, Mapping[str, Any]]:
        """Latest sportsbook lines for a game; never fails the Matchup.

        The read runs in a savepoint so a store error cannot poison the
        request's shared connection, and it yields nothing (``{}`` on every
        row) with a log line when it fails.
        """

        if self.sportsbook_reader is None:
            return {}
        try:
            if connection is None:
                return self.sportsbook_reader.book_lines(game_id, now=now, started=started)
            with connection.begin_nested():
                return self.sportsbook_reader.book_lines(
                    game_id, now=now, started=started, connection=connection
                )
        except Exception:
            logger.exception("Sportsbook book_lines read failed for game %s", game_id)
            return {}

    def _scores(
        self,
        player: _Participant,
        summary: PlayerSeasonLogSummary | None,
        diet: _PlayerDiet,
        opponent_id: int,
        windows: Mapping[str, TeamMatchupWindow | None],
        metric_indexes: Mapping[str, _WindowMetricIndex | None],
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> dict[str, Any]:
        memo: dict[tuple[str, str], dict[str, Any]] = {}
        withhold = player.source == GAME_LOG_SOURCE
        # Every scoreable category is scored, posted or not (#457): CourtAI
        # holds lines from only some books, so an unposted market may still be
        # offered.
        markets = dict.fromkeys((*player.market_categories, *self._historical_categories))
        return {
            market: {
                window_name: self._presented_window(
                    self._score_window(
                        market,
                        window_name,
                        metric_indexes[window_name],
                        opponent_id,
                        summary,
                        diet,
                        availability,
                        memo,
                    ),
                    withhold,
                )
                for window_name, window in windows.items()
            }
            for market in markets
        }

    @staticmethod
    def _presented_window(window: dict[str, Any], withhold_partial_blend: bool) -> dict[str, Any]:
        """Return one score window as the response carries it.

        A Historical Matchup withholds the Blend unless every input the score
        contract requires was present, so a mean of the surviving Bases is
        never presented as a complete blended score. Component evidence and the
        named gaps still ship. The memoized window keeps its computed Blend, so
        a combo still composes from its parts exactly as it did.
        """

        if not withhold_partial_blend or not window["missing_inputs"]:
            return window
        if window.get("blend") is None:
            return window
        return {**window, "blend": None}

    def _score_window(
        self,
        market: str,
        window_name: str,
        metric_index: _WindowMetricIndex | None,
        opponent_id: int,
        summary: PlayerSeasonLogSummary | None,
        diet: _PlayerDiet,
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
        memo: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[str, Any]:
        key = (market, window_name)
        if key not in memo:
            window = self._compute_score_window(
                market,
                window_name,
                metric_index,
                opponent_id,
                summary,
                diet,
                availability,
                memo,
            )
            # An unavailable cell names what it lacked instead of leaving the
            # reader to guess why no blend arrived.
            present = set(window["components"])
            if market in _COMBO_PARTS and summary is not None and summary.season_rate is not None:
                # One part's cell fills a combo component, so a Base counts
                # only when every part with volume that requires it supplied it.
                for part in _COMBO_PARTS[market]:
                    if summary.season_rate.per_game.get(part, 0.0) > 0:
                        supplied = memo[(part, window_name)]["components"]
                        present -= {base for base in _SCORE_INPUT_BASES[part] if base not in supplied}
            window["missing_inputs"] = self._missing_score_inputs(
                market, window_name, present, summary, availability
            )
            memo[key] = window
        return memo[key]

    @staticmethod
    def _missing_score_inputs(
        market: str,
        window_name: str,
        present: set[str],
        summary: PlayerSeasonLogSummary | None,
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> list[str]:
        """Name every score-contract input this window could not consume."""

        needs_rate = market in _SEASON_RATE_MARKETS
        rate_missing = summary is None or summary.season_rate is None
        missing = ["player_season_rate"] if needs_rate and rate_missing else []
        for base in _SCORE_INPUT_BASES.get(market, ()):
            if availability[base][window_name]["status"] != "available":
                missing.append(f"team_defense:{base}")
            elif base in present or (needs_rate and rate_missing):
                # A named missing Season rate already explains the gap; the
                # Diet evidence behind it was never consulted.
                continue
            elif base == "traditional":
                missing.append("team_defense:traditional")
            else:
                missing.append(f"player_diet:{base}")
        return missing

    def _compute_score_window(
        self,
        market: str,
        window_name: str,
        metric_index: _WindowMetricIndex | None,
        opponent_id: int,
        summary: PlayerSeasonLogSummary | None,
        diet: _PlayerDiet,
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
        memo: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[str, Any]:
        if market == "STKS":
            return self._stocks_score_window(window_name, metric_index, opponent_id, summary, availability)
        if market == "REB":
            return self._rebound_score_window(
                window_name,
                metric_index,
                opponent_id,
                summary,
                diet,
                availability,
            )
        if market in _COMBO_PARTS:
            return self._combo_score_window(
                market,
                window_name,
                metric_index,
                opponent_id,
                summary,
                diet,
                availability,
                memo,
            )
        components: dict[str, dict[str, Any]] = {}
        for base, stat_weights, slice_keys in (
            *_PRIMITIVE_SCORE_INPUTS.get(market, ()),
            *_OPTIONAL_SCORE_INPUTS.get(market, ()),
        ):
            component = self._diet_component(
                base=base,
                stat_weights=stat_weights,
                slice_keys=slice_keys,
                window_name=window_name,
                metric_index=metric_index,
                opponent_id=opponent_id,
                summary=summary,
                diet=diet,
                availability=availability,
            )
            if component is not None:
                components[base] = component
        traditional = self._traditional_component(
            market, window_name, metric_index, opponent_id, availability
        )
        if traditional is not None:
            components["traditional"] = traditional
        return {
            "components": components,
            "blend": self._blend_components(components),
        }

    def _blend_components(self, components: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
        """The Blend of a window's components: their plain mean.

        Every component present weighs the same; a component that could not be
        computed is simply absent from the mean rather than counted as zero.
        """

        if not components:
            return None
        return {
            "value": self._number(sum(cell["value"] for cell in components.values()) / len(components)),
            "thin": any(cell["thin"] for cell in components.values()),
        }

    def _rebound_score_window(
        self,
        window_name: str,
        metric_index: _WindowMetricIndex | None,
        opponent_id: int,
        summary: PlayerSeasonLogSummary | None,
        diet: _PlayerDiet,
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> dict[str, Any]:
        """REB: the Blend of the aggregate OPP_REB and the rebound-type diet.

        ``traditional`` anchors the window: without it (a pre-OPP_REB snapshot)
        the window is empty, as before.  ``rebound_types`` is optional: a player with
        no usable rebound diet, or a window whose Base is unavailable, has only
        the ``traditional`` component, so his Blend is that component and the
        response (``missing_inputs`` included) is as before the Base existed.
        """

        traditional = self._traditional_component("REB", window_name, metric_index, opponent_id, availability)
        if traditional is None:
            return {"components": {}, "blend": None}
        component = self._diet_component(
            base=REBOUND_TYPES_BASE,
            stat_weights=None,
            slice_keys=None,
            window_name=window_name,
            metric_index=metric_index,
            opponent_id=opponent_id,
            summary=summary,
            diet=diet,
            availability=availability,
        )
        components = {"traditional": traditional}
        if component is not None:
            components[REBOUND_TYPES_BASE] = component
        return {"components": components, "blend": self._blend_components(components)}

    def _traditional_component(
        self,
        market: str,
        window_name: str,
        metric_index: _WindowMetricIndex | None,
        opponent_id: int,
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> dict[str, Any] | None:
        value = self._traditional_value(market, window_name, metric_index, opponent_id, availability)
        if value is None:
            return None
        return {"value": self._number(value), "thin": False}

    @staticmethod
    def _traditional_value(
        market: str,
        window_name: str,
        metric_index: _WindowMetricIndex | None,
        opponent_id: int,
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> float | None:
        """The market's Traditional row: opponent allowed per 48 / league average - 1."""

        column = _TRADITIONAL_SCORE_COLUMNS.get(market)
        if (
            column is None
            or metric_index is None
            or availability["traditional"][window_name]["status"] != "available"
        ):
            return None
        identity = ("traditional", column, column)
        league = metric_index.league.get(identity)
        team = metric_index.teams.get(opponent_id, {}).get(identity)
        if league is None or team is None or league.average_allowed_per_48 <= 0:
            return None
        return team.allowed_per_48 / league.average_allowed_per_48 - 1

    def _stocks_score_window(
        self,
        window_name: str,
        metric_index: _WindowMetricIndex | None,
        opponent_id: int,
        summary: PlayerSeasonLogSummary | None,
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> dict[str, Any]:
        """STKS: STL and BLK Traditional rows weighed by his own per-game rates."""

        if summary is None or summary.season_rate is None:
            return {"components": {}, "blend": None}
        contributors = []
        for part in ("STL", "BLK"):
            weight = summary.season_rate.per_game.get(part, 0.0)
            value = self._traditional_value(part, window_name, metric_index, opponent_id, availability)
            if weight > 0 and value is not None:
                contributors.append((weight, value))
        if not contributors:
            return {"components": {}, "blend": None}
        total_weight = sum(weight for weight, _value in contributors)
        components = {
            "traditional": {
                "value": self._number(sum(weight * value for weight, value in contributors) / total_weight),
                "thin": (summary.season_rate.game_count < self.settings.matchup_scores.min_games),
            }
        }
        return {"components": components, "blend": self._blend_components(components)}

    def _combo_score_window(
        self,
        market: str,
        window_name: str,
        metric_index: _WindowMetricIndex | None,
        opponent_id: int,
        summary: PlayerSeasonLogSummary | None,
        diet: _PlayerDiet,
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
        memo: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[str, Any]:
        if summary is None or summary.season_rate is None:
            return {"components": {}, "blend": None}
        weights = {part: summary.season_rate.per_game.get(part, 0.0) for part in _COMBO_PARTS[market]}
        total_positive_weight = sum(weight for weight in weights.values() if weight > 0)
        part_scores = {
            part: self._score_window(
                part,
                window_name,
                metric_index,
                opponent_id,
                summary,
                diet,
                availability,
                memo,
            )
            for part, weight in weights.items()
            if weight > 0
        }
        degraded = any(score["blend"] is None for score in part_scores.values())
        components = {}
        season_rate_thin = summary.season_rate.game_count < self.settings.matchup_scores.min_games
        for base in DEFENSE_BASES:
            contributors = [
                (weights[part], score["components"][base])
                for part, score in part_scores.items()
                if base in score["components"]
            ]
            if not contributors:
                continue
            components[base] = {
                "value": self._number(
                    sum(weight * cell["value"] for weight, cell in contributors) / total_positive_weight
                ),
                "thin": (degraded or any(cell["thin"] for _weight, cell in contributors)),
            }
            if season_rate_thin:
                components[base]["thin"] = True
        blend_contributors = [
            (weights[part], score["blend"])
            for part, score in part_scores.items()
            if score["blend"] is not None
        ]
        if not blend_contributors:
            return {"components": components, "blend": None}
        blend = {
            "value": self._number(
                sum(weight * cell["value"] for weight, cell in blend_contributors) / total_positive_weight
            ),
            "thin": (
                summary.season_rate.game_count < self.settings.matchup_scores.min_games
                or degraded
                or any(cell["thin"] for _weight, cell in blend_contributors)
            ),
        }
        return {"components": components, "blend": blend}

    def _diet_component(
        self,
        *,
        base: str,
        stat_weights: Mapping[str, float] | None,
        slice_keys: frozenset[str] | None,
        window_name: str,
        metric_index: _WindowMetricIndex | None,
        opponent_id: int,
        summary: PlayerSeasonLogSummary | None,
        diet: _PlayerDiet,
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> dict[str, Any] | None:
        if metric_index is None or availability[base][window_name]["status"] != "available":
            return None
        facts = diet.by_base[base]
        observed_share = diet.observed_shares[base]
        if observed_share is None:
            return None
        selected_facts = tuple(fact for fact in facts if slice_keys is None or fact.slice_key in slice_keys)
        if not selected_facts:
            return None
        if base == "play_types":
            # The Log Workspace rating scores the same crossing, so the
            # arithmetic is stated once in the domain instead of twice here.
            # play_types carries a single stat whose weight cancels inside the
            # opponent/league ratio, so the domain takes bare per-48 values.
            (stat_key,) = stat_weights
            shares = self._play_type_shares(selected_facts, stat_key)
            if shares is None:
                return None
            identities = {fact.slice_key: (base, fact.slice_key, stat_key) for fact in selected_facts}
            opponent_metrics = metric_index.teams.get(opponent_id, {})
            value = play_type_matchup(
                shares,
                {
                    slice_key: metric.allowed_per_48
                    for slice_key, identity in identities.items()
                    if (metric := opponent_metrics.get(identity)) is not None
                },
                {
                    slice_key: metric.average_allowed_per_48
                    for slice_key, identity in identities.items()
                    if (metric := metric_index.league.get(identity)) is not None
                },
            )
            if value is None:
                return None
        else:
            own_shares = (
                self._own_shot_stat_shares(selected_facts, stat_weights)
                if base == "shot_types" and stat_weights
                else None
            )
            if slice_keys is None:
                positive_facts = []
                for fact in selected_facts:
                    share = fact.share if own_shares is None else own_shares[fact.slice_key]
                    if share > 0:
                        positive_facts.append((fact, share))
                weighted_facts = tuple(positive_facts)
            else:
                selected_volume = sum(fact.volume for fact in selected_facts)
                if selected_volume <= 0:
                    return None
                weighted_facts = tuple(
                    (fact, fact.volume / selected_volume) for fact in selected_facts if fact.volume > 0
                )
            if not weighted_facts:
                return None
            total = 0.0
            weight_total = 0.0
            slice_reads: list[dict[str, Any]] = []
            for fact, share in weighted_facts:
                league_value = 0.0
                team_value = 0.0
                slice_key = (
                    _SHOT_TYPE_STORED_SLICES.get(fact.slice_key, fact.slice_key)
                    if base == "shot_types"
                    else fact.slice_key
                )
                mix_kind = (
                    _PLAYER_MIX_SHOT_STATS.get(frozenset(stat_weights))
                    if base == "shot_types" and stat_weights
                    else None
                )
                resolved_weights = stat_weights or {fact.slice_key: 1.0}
                for stat_key, weight in resolved_weights.items():
                    identity = (base, slice_key, stat_key)
                    league = metric_index.league.get(identity)
                    team = metric_index.teams.get(opponent_id, {}).get(identity)
                    if league is None or team is None:
                        return None
                    league_value += weight * league.average_allowed_per_48
                    team_value += weight * team.allowed_per_48
                if league_value == 0 and team_value == 0:
                    continue
                if league_value <= 0:
                    return None
                ratio = team_value / league_value
                if mix_kind is not None:
                    ratio, own_mix = self._player_mix_ratio(
                        fact, mix_kind, stat_weights, slice_key, metric_index, opponent_id, ratio
                    )
                    # A slice scored without his own split is not "for his mix".
                    if own_mix:
                        slice_reads.append(
                            {
                                "key": fact.slice_key,
                                "percent_vs_league_average": self._number((ratio - 1) * 100),
                            }
                        )
                total += share * ratio
                weight_total += share
            if weight_total == 0:
                return None
            value = total - weight_total
        cell = {
            "value": self._number(value),
            "thin": diet_evidence_thin(
                base=base,
                observed_share=observed_share,
                selected_facts=selected_facts,
                summary=summary,
                settings=self.settings.matchup_scores,
            ),
        }
        if base == "shot_types" and slice_reads:
            cell["slices"] = slice_reads
        return cell

    @staticmethod
    def _play_type_shares(facts: Sequence[StoredPlayerDietFact], stat_key: str) -> dict[str, float] | None:
        """The player's play-type weights for one stat.

        Points read his possession shares.  Turnovers and free-throw trips read
        his own count by play type over his observed total, so a play type he
        never turns it over in weighs nothing; a Diet without the counts, or
        with none at all, has no such mix.
        """

        count_field = _PLAY_TYPE_EVENT_COUNTS.get(stat_key)
        if count_field is None:
            return {fact.slice_key: fact.share for fact in facts}
        if any(fact.play_type_events is None for fact in facts):
            return None
        counts = {fact.slice_key: getattr(fact.play_type_events, count_field) for fact in facts}
        total = sum(counts.values())
        if total <= 0:
            return None
        return {slice_key: count / total for slice_key, count in counts.items()}

    @staticmethod
    def _own_shot_stat_shares(
        facts: Sequence[StoredPlayerDietFact], stat_weights: Mapping[str, float]
    ) -> dict[str, float] | None:
        """The player's shot-type weights for a single-stat shooting market.

        His own count of that stat in each shot type over his total, so a shot
        type where he takes none of it (threes inside 10 ft) weighs nothing:
        attempts for FG2A/FG3A, makes for FG2M/FG3M, falling back to attempts
        when he made none.  ``None`` (his overall shares stand) for any other
        market, or when a fact has no shooting split or he has none of the stat.
        """

        fields = _OWN_SHOT_STAT_FIELDS.get(frozenset(stat_weights))
        if fields is None or any(fact.shooting is None for fact in facts):
            return None
        for count_field in fields:
            counts = {fact.slice_key: getattr(fact.shooting, count_field) for fact in facts}
            total = sum(counts.values())
            if total > 0:
                return {slice_key: count / total for slice_key, count in counts.items()}
        return None

    @staticmethod
    def _player_mix_ratio(
        fact: Any,
        mix_kind: str,
        stat_weights: Mapping[str, float],
        slice_key: str,
        metric_index: _WindowMetricIndex,
        opponent_id: int,
        opponent_mix_ratio: float,
    ) -> tuple[float, bool]:
        """One shot type's opponent/league ratio, weighing twos and threes by his own mix.

        ``p2 * (T2 / L2) + p3 * (T3 / L3)`` where the player's split is read
        from his made shots in the slice, each scaled by its stat weight
        (``2 * FG2M`` against ``3 * FG3M`` for points, ``FG2M`` against
        ``FG3M`` for FGM), falling back to his attempts on the same weights
        when he made none, or from his attempts for the attempt markets. A slice where the league
        has no threes (or no twos) reduces to the other ratio. With no shooting
        split to read, the opponent-mix ratio stands and the flag is false.

        Returns the ratio and whether it came from his own mix.
        """

        shooting = fact.shooting
        if shooting is None:
            return opponent_mix_ratio, False
        if mix_kind == "attempts":
            two, three = shooting.two_point_attempts, shooting.three_point_attempts
            stats = ("FG2A", "FG3A")
        else:
            two_weight, three_weight = stat_weights["FG2M"], stat_weights["FG3M"]
            two = two_weight * shooting.two_point_makes
            three = three_weight * shooting.three_point_makes
            if two + three <= 0:
                two = two_weight * shooting.two_point_attempts
                three = three_weight * shooting.three_point_attempts
            stats = ("FG2M", "FG3M")
        if two + three <= 0:
            return opponent_mix_ratio, False
        parts = []
        for stat_key in stats:
            identity = ("shot_types", slice_key, stat_key)
            league = metric_index.league[identity].average_allowed_per_48
            team = metric_index.teams[opponent_id][identity].allowed_per_48
            parts.append((team, league))
        (team_two, league_two), (team_three, league_three) = parts
        if league_three <= 0 < league_two:
            return team_two / league_two, True
        if league_two <= 0 < league_three:
            return team_three / league_three, True
        if league_two <= 0:
            return opponent_mix_ratio, False
        p_two = two / (two + three)
        return p_two * (team_two / league_two) + (1 - p_two) * (team_three / league_three), True

    @staticmethod
    def _availability(window: TeamMatchupWindow | None, base: str) -> dict[str, Any]:
        if not window:
            return {"status": "missing", "unavailable_reason": "not_stored"}
        observation = next((item for item in window.observations if item.surface == base), None)
        if observation is None:
            return {"status": "missing", "unavailable_reason": "not_stored"}
        state = {
            "status": observation.status,
            "unavailable_reason": observation.unavailable_reason,
        }
        publication = observation.publication
        # Only a read that departed from its ordinary date ordering owes the
        # reader an explanation, so the key stays absent otherwise.
        if publication is not None and publication.reason:
            state["reason"] = publication.reason
        return state

    @classmethod
    def _surface_availability(
        cls,
        windows: Mapping[str, TeamMatchupWindow | None],
        metric_indexes: Mapping[str, _WindowMetricIndex | None],
        team_ids: Sequence[int],
    ) -> dict[str, dict[str, dict[str, Any]]]:
        identities = cls._metric_identities(metric_indexes)
        expected_by_base = {
            base: {
                (slice_key, stat_key)
                for metric_base, slice_key, stat_key in identities
                if metric_base == base
            }
            for base in DEFENSE_BASES
        }
        result: dict[str, dict[str, dict[str, Any]]] = {}
        for base in DEFENSE_BASES:
            result[base] = {}
            expected = expected_by_base[base]
            if base == "traditional":
                expected = (expected | _REQUIRED_TRADITIONAL_IDENTITIES) - _OPTIONAL_TRADITIONAL_IDENTITIES
            for window_name, window in windows.items():
                metric_index = metric_indexes[window_name]
                state = cls._availability(window, base)
                if base == "play_types" and window_name == "last_15":
                    # NBA Synergy exposes no bounded Last-15/date window.
                    # Keep this exact public reason even when an older legacy
                    # snapshot happened to contain a similarly named row.
                    result[base][window_name] = {
                        "status": "unavailable",
                        "unavailable_reason": "provider_window_unsupported",
                    }
                    continue
                if state["status"] != "available" or metric_index is None:
                    result[base][window_name] = state
                    continue
                if any(team_id not in metric_index.teams for team_id in team_ids):
                    result[base][window_name] = {
                        "status": "missing",
                        "unavailable_reason": "team_not_in_governed_roster",
                    }
                    continue
                league_identities = {
                    (slice_key, stat_key)
                    for metric_base, slice_key, stat_key in metric_index.league
                    if metric_base == base
                }
                team_identities = {
                    team_id: {
                        (slice_key, stat_key)
                        for metric_base, slice_key, stat_key in metric_index.teams[team_id]
                        if metric_base == base
                    }
                    for team_id in team_ids
                }
                slice_sets = (
                    {
                        slice_key
                        for metric_base, slice_key, _stat_key in metric_index.league
                        if metric_base == base
                    },
                    *(
                        {
                            slice_key
                            for metric_base, slice_key, _stat_key in metric_index.teams[team_id]
                            if metric_base == base
                        }
                        for team_id in team_ids
                    ),
                )
                missing_governed_slice = base == "shot_zones" and any(
                    not _GOVERNED_SHOT_ZONES.issubset(slice_set) for slice_set in slice_sets
                )
                invalid_shot_types = base == "shot_types" and any(
                    slice_set != _GOVERNED_SHOT_TYPES for slice_set in slice_sets
                )
                if (
                    missing_governed_slice
                    or invalid_shot_types
                    or not expected.issubset(league_identities)
                    or any(not expected.issubset(team_identities[team_id]) for team_id in team_ids)
                ):
                    result[base][window_name] = {
                        "status": "unavailable",
                        "unavailable_reason": "legacy_surface_incomplete",
                    }
                    continue
                result[base][window_name] = state
        # Each Base window names the season it was served from: a trailing
        # family's Base stays on the previous season after a cutover.
        for base, states in result.items():
            for window_name, state in states.items():
                window = windows[window_name]
                season = None
                if window is not None and state["status"] == "available":
                    season = window.fact_scopes.get(base, window.scope).season
                states[window_name] = {**state, "season": season, "window_games": None}
        return result

    @staticmethod
    def _metric_identities(
        metric_indexes: Mapping[str, _WindowMetricIndex | None],
    ) -> tuple[tuple[str, str, str], ...]:
        identities = {
            identity
            for metric_index in metric_indexes.values()
            if metric_index is not None
            for identity in metric_index.league
            if identity[0] != "shot_zones" or identity[1] in _GOVERNED_SHOT_ZONES
            if identity[0] != "shot_types" or identity[1] in _SHOT_TYPE_DISPLAY_SLICES
            if identity not in IMPOSSIBLE_DEFENSE_SHEET_IDENTITIES
        }
        return tuple(sorted(identities, key=defense_sheet_sort_key))

    @classmethod
    def _league_window_value(
        cls,
        metric_index: _WindowMetricIndex | None,
        base: str,
        slice_key: str,
        stat_key: str,
        availability: Mapping[str, Any],
    ) -> dict[str, float] | None:
        if availability["status"] != "available" or metric_index is None:
            return None
        metric = metric_index.league.get((base, slice_key, stat_key))
        if metric is None:
            if base == "traditional" and (slice_key, stat_key) in _OPTIONAL_TRADITIONAL_IDENTITIES:
                return None
            raise ProviderUnavailableError("Stored matchup league facts are incomplete.")
        return {
            "average_allowed_per_48": cls._number(metric.average_allowed_per_48),
            "sigma": cls._number(metric.sigma),
        }

    @classmethod
    def _team_window_value(
        cls,
        metric_index: _WindowMetricIndex | None,
        team_id: int,
        base: str,
        slice_key: str,
        stat_key: str,
        availability: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        if availability["status"] != "available" or metric_index is None:
            return None
        metric = metric_index.teams.get(team_id, {}).get((base, slice_key, stat_key))
        if metric is None:
            if base == "traditional" and (slice_key, stat_key) in _OPTIONAL_TRADITIONAL_IDENTITIES:
                return None
            raise ProviderUnavailableError("Stored matchup team facts are incomplete.")
        return {
            "allowed_per_48": cls._number(metric.allowed_per_48),
            "percent_vs_league_average": (
                None
                if metric.percent_vs_league_average is None
                else cls._number(metric.percent_vs_league_average)
            ),
            "sigma_deviation": cls._number(metric.sigma_deviation),
            "rank": metric.rank,
        }

    @classmethod
    def _league_column_value(
        cls,
        metric_index: _WindowMetricIndex | None,
        key: str,
        availability: Mapping[str, Any],
    ) -> dict[str, float] | None:
        value = cls._league_window_value(metric_index, "traditional", key, key, availability)
        if value is None:
            return None
        return {
            "average_per_48": value["average_allowed_per_48"],
            "sigma": value["sigma"],
        }

    @classmethod
    def _team_column_value(
        cls,
        metric_index: _WindowMetricIndex | None,
        team_id: int,
        key: str,
        availability: Mapping[str, Any],
    ) -> dict[str, float | None] | None:
        value = cls._team_window_value(metric_index, team_id, "traditional", key, key, availability)
        if value is None:
            return None
        return {
            "per_48": value["allowed_per_48"],
            "percent_vs_league_average": value["percent_vs_league_average"],
        }

    @staticmethod
    def _metric_key(base: str, slice_key: str, stat_key: str) -> str:
        # The ``sheet:`` game-log Team Filters resolve these same keys.
        return defense_sheet_row_key(base, slice_key, stat_key)

    @staticmethod
    def _metric_label(base: str, slice_key: str, stat_key: str) -> str:
        return defense_sheet_row_label(base, slice_key, stat_key)

    def _game_context(self, game_id: str, connection: Connection | None) -> dict[str, Any]:
        """The game's stored team context, or the unavailable block when none is stored."""

        if self.game_context is None:
            return {
                "status": "unavailable",
                "computed_at": None,
                "teams": [],
                "game_line": unavailable_game_line(),
            }
        return self.game_context.read(game_id, connection=connection)

    @staticmethod
    def _event_team(event: Mapping[str, Any], team_id: int) -> Mapping[str, Any]:
        for side in ("away_team", "home_team"):
            team = event.get(side)
            if isinstance(team, Mapping) and int(team["id"]) == team_id:
                return team
        raise ProviderUnavailableError("Stored matchup team identity is incomplete.")

    @staticmethod
    def _event_date(event: Mapping[str, Any]) -> date:
        return parse_utc_iso(str(event["scheduled_at"])).astimezone(EASTERN).date()

    @staticmethod
    def _game(event: Mapping[str, Any]) -> dict[str, Any]:
        game_id = str(event["nba_game_id"])
        classification = resolve_stored_event_classification(game_id, str(event.get("classification") or ""))
        return SlateService._game(
            event,
            classification=classification.display,
            canonical_kind=classification.kind,
        )

    def _stats_freshness(
        self,
        season: str,
        *,
        connection: Connection | None = None,
    ) -> dict[str, Any]:
        completed = call_with_read_scope(
            self.stats_freshness.get, connection=connection
        ).last_successful_completion
        status = "missing"
        if completed is not None:
            completed = assume_utc(completed)
            latest_completed_game = call_with_read_scope(
                self.event_catalog.latest_final_scheduled_at,
                season,
                connection=connection,
            )
            status = (
                "stale"
                if latest_completed_game is not None and completed < latest_completed_game
                else "fresh"
            )
        return {
            "status": status,
            "retrieved_at": (completed.isoformat() if completed is not None else None),
        }

    @classmethod
    def _team_window_freshness(
        cls,
        window: TeamMatchupWindow | None,
        availability: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        surfaces = {
            base: {
                **{
                    key: value
                    for key, value in availability[base].items()
                    if key not in _SERVING_SEASON_STATE_KEYS
                },
                "retrieved_at": cls._observation_time(window, base),
            }
            for base in DEFENSE_BASES
        }
        aggregated = [surface for base, surface in surfaces.items() if base not in _AGGREGATE_EXEMPT_BASES]
        statuses = {surface["status"] for surface in aggregated}
        if statuses == {"available"}:
            status = "fresh"
        elif "unavailable" in statuses:
            status = "unavailable"
        else:
            status = "missing"
        retrieved = sorted(
            surface["retrieved_at"] for surface in aggregated if surface["retrieved_at"] is not None
        )
        return {
            "status": status,
            "retrieved_at": retrieved[0] if retrieved else None,
            "surfaces": surfaces,
        }

    @classmethod
    def _team_matchups_freshness(
        cls,
        windows: Mapping[str, TeamMatchupWindow | None],
        availability: Mapping[str, Mapping[str, Mapping[str, Any]]],
    ) -> dict[str, Any]:
        return {
            name: cls._team_window_freshness(
                window,
                {base: availability[base][name] for base in DEFENSE_BASES},
            )
            for name, window in windows.items()
        }

    @staticmethod
    def _observation_time(window: TeamMatchupWindow | None, base: str) -> str | None:
        if not isinstance(window, TeamMatchupWindow):
            return None
        observation = next((item for item in window.observations if item.surface == base), None)
        if (
            observation is None
            or observation.status == "missing"
            or observation.retrieved_at is None
            or observation.retrieved_at == datetime.min
        ):
            return None
        return assume_utc(observation.retrieved_at).isoformat()

    @staticmethod
    def _diet_freshness(diets: PlayerDietResult) -> dict[str, Any]:
        observations = {item.base: item for item in diets.observations}
        surfaces = {}
        for base in PLAYER_DIET_BASES:
            observation = observations.get(base)
            surfaces[base] = {
                "status": observation.status if observation else "missing",
                "unavailable_reason": (observation.unavailable_reason if observation else "not_stored"),
                "retrieved_at": (assume_utc(observation.retrieved_at).isoformat() if observation else None),
            }
        aggregated = [surface for base, surface in surfaces.items() if base not in _AGGREGATE_EXEMPT_BASES]
        statuses = {surface["status"] for surface in aggregated}
        status = (
            "fresh"
            if statuses == {"available"}
            else "unavailable"
            if "unavailable" in statuses
            else "missing"
        )
        retrieved = sorted(
            surface["retrieved_at"] for surface in aggregated if surface["retrieved_at"] is not None
        )
        return {
            "status": status,
            "retrieved_at": retrieved[0] if retrieved else None,
            "surfaces": surfaces,
        }

    @staticmethod
    def _timestamped_status(value: PlayerGameLogReadFreshness) -> dict[str, Any]:
        return {
            "status": value.status,
            "retrieved_at": (
                assume_utc(value.retrieved_at).isoformat() if value.retrieved_at is not None else None
            ),
        }

    @staticmethod
    def _number(value: float) -> float:
        return round(float(value), _WIRE_PRECISION)


__all__ = [
    "CURRENT_MODE",
    "DEFENSE_BASES",
    "DEFENSIVE_COLUMNS",
    "HISTORICAL_MODE",
    "MATCHUP_PROJECTION_ONLY_STREAM_KEYS",
    "MATCHUP_PUBLICATION_STREAM_KEYS",
    "MatchupComposeCache",
    "MatchupService",
    "diet_evidence_thin",
    "observed_diet_share",
    "slice_markets",
]
