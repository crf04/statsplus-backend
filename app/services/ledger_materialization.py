"""Inactive materialization services for ledger-derived publication streams."""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from math import isfinite
from typing import Any, ClassVar
from uuid import uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.domain.rebound_types import REBOUND_TYPE_ATTRIBUTES
from app.domain.slate_time import slate_date_for_instant
from app.models.canonical_game_ledger import CanonicalGameLedgerGame
from app.models.collection_control import CollectionManifest, CollectionObservation, CompositionJob
from app.services.canonical_game_ledger import (
    LEDGER_PROVIDER_COUNT_KEYS,
    CanonicalGame,
    CanonicalGameLedgerRepository,
    LedgerPublicationRecord,
    PlayerGameFact,
    rows_identify_fallback_evidence,
    validate_canonical_season,
)
from app.services.collection_control import LedgerPublicationComposition
from app.services.ledger_derivations import (
    AssistLocationFact,
    AssistLocationWindowMaterialization,
    PlayerPer36Fact,
    ReboundTypeWindowMaterialization,
    TeamWindowMaterialization,
    TraditionalOpponentFact,
    derive_assist_location_facts,
    derive_player_assist_diet_rows,
    derive_player_per36_facts,
    derive_player_rebound_type_diet_rows,
    derive_traditional_opponent_facts,
    materialize_assist_location_window,
    materialize_rebound_type_window,
    materialize_team_window,
)
from app.services.ledger_lineage import LedgerEvidence, LedgerLineage
from app.services.ledger_parity import (
    LedgerParityArtifactRepository,
    LedgerParityReport,
    SemanticDifference,
    compare_ledger_to_legacy,
)


class LedgerMaterializationUnavailable(ValueError):
    """A derived stream cannot be published from complete governed facts."""


@dataclass(frozen=True, slots=True)
class LedgerMaterialization:
    season: str
    as_of: date
    traditional_opponent: tuple[TraditionalOpponentFact, ...]
    assist_locations: tuple[AssistLocationFact, ...]
    player_per36: tuple[PlayerPer36Fact, ...]
    season_window: TeamWindowMaterialization
    l15_window: TeamWindowMaterialization
    assist_location_season: AssistLocationWindowMaterialization | None
    assist_location_l15: AssistLocationWindowMaterialization | None
    #: ``None`` when the assist facts this base needs are unavailable, when
    #: the Diet derivation itself raises (incomplete assist-location
    #: evidence -- see ``derive_player_assist_diet_rows``), or when the
    #: derived row list is empty (every player skipped).  Runtime
    #: success/failure for ``player_assist_locations`` keys off this field,
    #: never off ``assist_locations``: the two derivations share governed
    #: evidence but fail independently.
    player_assist_diet: Mapping[str, Any] | None = None
    #: The Rebound Types windows and Diet (#234).  ``None`` whenever the
    #: window's games never derived the miss-type split, or when its six slices
    #: do not add up to the player-credited ``OPP_REB`` count; each fails
    #: independently of the others and of the assist-location streams.
    rebound_type_season: ReboundTypeWindowMaterialization | None = None
    rebound_type_l15: ReboundTypeWindowMaterialization | None = None
    player_rebound_diet: Mapping[str, Any] | None = None


def _pbp_metrics(
    player: PlayerGameFact, row: Mapping[str, Any], *, fouls_observed: bool
) -> dict[str, int | float]:
    """PBPStats omits zero counts. Reject splits invalidated by a box-score correction."""
    result: dict[str, int | float] = {}
    quality = row.get("ShotQualityAvg")
    if player.field_goals_attempted and type(quality) in (int, float) and 0 <= quality <= 1.5:
        result["pbp_shot_quality"] = quality

    def counts(*keys: str) -> tuple[int, ...] | None:
        values = tuple(row.get(key, 0) for key in keys)
        return values if all(type(n) is int and n >= 0 for n in values) else None

    def corrected(wire: str) -> bool:
        return LEDGER_PROVIDER_COUNT_KEYS.get(wire) in row

    assists = counts("TwoPtAssists", "ThreePtAssists", "AssistPoints")
    if assists:
        twos, threes, points = assists
        if twos + threes == player.assists and 2 * twos + 3 * threes == points:
            result["pbp_ast_points"] = points

    split = counts("PtsAssisted2s", "PtsUnassisted2s", "PtsAssisted3s", "PtsUnassisted3s")
    if split:
        a2, u2, a3, u3 = split
        if (
            a2 + u2 == 2 * player.two_pointers_made
            and a3 + u3 == 3 * player.three_pointers_made
            and u2 % 2 == 0
            and u3 % 3 == 0
        ):
            result["pbp_unassisted_fgm"] = u2 // 2 + u3 // 3

    fouls = counts(*_SHOOTING_FOUL_FIELDS)
    if fouls_observed and fouls:
        result["pbp_shooting_fouls_drawn"] = sum(fouls)
        result["pbp_2pt_fouls_drawn"], result["pbp_3pt_fouls_drawn"] = fouls

    trips = counts("2pt And 1 Free Throw Trips", "3pt And 1 Free Throw Trips")
    if (
        trips
        and (fouls_observed or any(trips))
        and trips[0] <= player.two_pointers_made
        and trips[1] <= player.three_pointers_made
        and not corrected("FG2M")
        and not corrected("FG3M")
    ):
        result["pbp_and_one_trips"] = sum(trips)

    for kind, attempted in ((2, player.two_pointers_attempted), (3, player.three_pointers_attempted)):
        distance = row.get(f"Avg{kind}ptShotDistance")
        if (
            attempted
            and not corrected(f"FG{kind}A")
            and type(distance) in (int, float)
            and distance >= 0
            and isfinite(distance)
        ):
            result[f"pbp_avg_{kind}pt_distance"] = distance

    for wire, field, total, limit in (
        ("PtsPutbacks", "pbp_putback_pts", "Points", player.points),
        ("SecondChancePoints", "pbp_second_chance_pts", "Points", player.points),
        ("PenaltyPoints", "pbp_penalty_pts", "Points", player.points),
        ("SelfOReb", "pbp_self_oreb", "OffRebounds", player.offensive_rebounds),
        ("RecoveredBlocks", "pbp_recovered_blk", "Blocks", player.blocks),
    ):
        value = counts(wire)
        if value and value[0] <= limit and not corrected(total):
            result[field] = value[0]

    steals = counts("BadPassSteals", "LostBallSteals")
    if steals and sum(steals) == player.steals:
        result["pbp_bad_pass_stl"], result["pbp_lost_ball_stl"] = steals

    turnovers = counts("LiveBallTurnovers", "DeadBallTurnovers")
    if turnovers and sum(turnovers) == player.turnovers:
        live, dead = turnovers
        result["pbp_live_tov"], result["pbp_dead_tov"] = turnovers
        # PBPStats assigns every live turnover to one of these two types.
        # Out-of-bounds plays are separate dead-ball counters, alongside travels etc.
        causes = counts(
            "BadPassTurnovers",
            "LostBallTurnovers",
            "BadPassOutOfBoundsTurnovers",
            "LostBallOutOfBoundsTurnovers",
        )
        if causes:
            bad, lost, bad_out, lost_out = causes
            if bad + lost == live and bad_out + lost_out <= dead:
                result["pbp_bad_pass_tov"] = bad + bad_out
                result["pbp_lost_ball_tov"] = lost + lost_out
    return result


_SHOOTING_FOUL_FIELDS = ("TwoPtShootingFoulsDrawn", "ThreePtShootingFoulsDrawn")


def player_game_log_rows(game: CanonicalGame) -> Iterable[dict[str, Any]]:
    """Compose typed facts with the same observation's in-memory FullGame evidence."""
    fallback = rows_identify_fallback_evidence(row.payload for row in game.raw_rows if row.row_type == "team")
    evidence = {
        row.entity_id: row.payload for row in game.raw_rows if row.row_type == "player" and not fallback
    }
    fouls_observed = any(
        row.get(key) is not None for row in evidence.values() for key in _SHOOTING_FOUL_FIELDS
    )
    for player in game.player_facts:
        raw = evidence.get(player.player_id)
        yield {
            "season": game.season,
            **(_pbp_metrics(player, raw, fouls_observed=fouls_observed) if raw else {}),
            "season_type": game.season_type,
            "game_id": game.game_id,
            "game_date": game.game_date,
            "opponent_team_id": (
                game.away_team_id if player.team_id == game.home_team_id else game.home_team_id
            ),
            "opponent_team_tricode": (
                game.away_team_tricode if player.team_id == game.home_team_id else game.home_team_tricode
            ),
            "is_home": player.team_id == game.home_team_id,
            **{
                key: value
                for key, value in _json_default(player).items()
                if key not in REBOUND_TYPE_ATTRIBUTES
            },
            # PlayerGameFact keeps two-/three-point primitives while the
            # public log contract exposes aggregate field-goal columns.
            "field_goals_made": player.field_goals_made,
            "field_goals_attempted": player.field_goals_attempted,
        }


class LedgerMaterializationService:
    """Compose ledger-derived streams and record inactive publication metadata."""

    def __init__(
        self,
        repository: CanonicalGameLedgerRepository,
        *,
        parity_repository: LedgerParityArtifactRepository,
        parity_reader,
        publication_service=None,
        clock=None,
    ) -> None:
        self.repository = repository
        self.parity_repository = parity_repository
        self.parity_reader = parity_reader
        self.publication_service = publication_service
        self.clock = clock or (lambda: datetime.now(UTC))

    def compose(
        self,
        games: Iterable[CanonicalGame],
        *,
        season: str,
        as_of: date,
        cutoff: datetime | None = None,
        expected_game_ids: frozenset[str] | None = None,
        expected_l15_game_ids: Mapping[int, frozenset[str]] | None = None,
        team_ids: frozenset[int] | None = None,
        require_assist_locations: bool = False,
        activate: bool = False,
        recomposition_reason: str | None = None,
        source_observation_ids_by_game: Mapping[str, str] | None = None,
        candidate_stream_keys: frozenset[str] | None = None,
        composition_job_ids: Mapping[str, str] | None = None,
        session: Session | None = None,
        manifest_id: str | None = None,
    ) -> LedgerMaterialization:
        canonical_season = validate_canonical_season(season)
        if expected_game_ids is None or set(
            self.repository.game_checksums(
                canonical_season,
                through=as_of,
                connection=session.connection() if session is not None else None,
            )
        ) != set(expected_game_ids):
            raise LedgerMaterializationUnavailable(
                "stored eligible game IDs must exactly equal governed game IDs"
            )
        supplied = tuple(games)
        eligible = tuple(
            game for game in supplied if game.season == canonical_season and game.game_date <= as_of
        )
        season_window = materialize_team_window(
            supplied,
            season=canonical_season,
            as_of=as_of,
            expected_game_ids=expected_game_ids,
            team_ids=team_ids,
        )
        l15_window = materialize_team_window(
            supplied,
            season=canonical_season,
            as_of=as_of,
            window_games=15,
            expected_game_ids=expected_game_ids,
            expected_team_game_ids=expected_l15_game_ids,
            team_ids=team_ids,
        )
        season_status = "complete" if season_window.complete else "unavailable"
        l15_status = "complete" if l15_window.complete else "unavailable"
        season_reason = (
            None if season_window.complete else season_window.reason or "Season ledger is incomplete"
        )
        l15_reason = None if l15_window.complete else l15_window.reason or "L15 ledger is incomplete"
        traditional = derive_traditional_opponent_facts(eligible)
        try:
            assists = derive_assist_location_facts(eligible)
        except ValueError as error:
            if require_assist_locations:
                raise LedgerMaterializationUnavailable(str(error)) from error
            assists = ()
        # The player assist-location Diet is ledger-composed like the other
        # ledger streams and stands on the same governed evidence as
        # ``assists`` above, but it is derived and failed independently: a
        # Diet-only failure must not abort the rest of this slice (#280
        # review F1).  ``player_assist_diet`` is ``None`` whenever ``assists``
        # is unavailable, the Diet derivation raises, or its row list is
        # empty (every player skipped) -- see F2.
        player_assist_diet: dict[str, Any] | None = None
        if assists:
            try:
                assist_diet_rows = list(derive_player_assist_diet_rows(eligible))
            except ValueError as error:
                if require_assist_locations:
                    raise LedgerMaterializationUnavailable(str(error)) from error
                assist_diet_rows = []
            if assist_diet_rows:
                player_assist_diet = {"base": "assist_locations", "rows": assist_diet_rows}
        per36 = derive_player_per36_facts(eligible, season=canonical_season, cutoff=as_of)
        if team_ids is None or expected_game_ids is None:
            raise LedgerMaterializationUnavailable(
                "assist-location windows require exact governed teams and game IDs"
            )
        # Each assist window stands on its own governed game set: one game
        # without a location observation makes the Season window (and the
        # season-wide fact tuple) unavailable without touching an L15 window
        # that never selects that game.
        assist_season = assist_l15 = None
        try:
            assist_season = materialize_assist_location_window(
                eligible,
                season=canonical_season,
                as_of=as_of,
                expected_game_ids=expected_game_ids,
                team_ids=team_ids,
            )
        except ValueError as error:
            if require_assist_locations:
                raise LedgerMaterializationUnavailable(str(error)) from error
        try:
            assist_l15 = materialize_assist_location_window(
                eligible,
                season=canonical_season,
                as_of=as_of,
                window_games=15,
                expected_game_ids=expected_game_ids,
                expected_team_game_ids=expected_l15_game_ids,
                team_ids=team_ids,
            )
        except ValueError as error:
            if require_assist_locations:
                raise LedgerMaterializationUnavailable(str(error)) from error
        # Rebound Types stand on the same governed evidence but fail on their
        # own: a game that never derived the miss-type split (a LiveData
        # fallback, or one awaiting the backfill) makes only these streams
        # unavailable, and so does an identity failure against ``OPP_REB``.
        rebound_season = rebound_l15 = None
        with contextlib.suppress(ValueError):
            rebound_season = materialize_rebound_type_window(
                eligible,
                season=canonical_season,
                as_of=as_of,
                expected_game_ids=expected_game_ids,
                team_ids=team_ids,
            )
        with contextlib.suppress(ValueError):
            rebound_l15 = materialize_rebound_type_window(
                eligible,
                season=canonical_season,
                as_of=as_of,
                window_games=15,
                expected_game_ids=expected_game_ids,
                expected_team_game_ids=expected_l15_game_ids,
                team_ids=team_ids,
            )
        player_rebound_diet: dict[str, Any] | None = None
        try:
            rebound_diet_rows = list(derive_player_rebound_type_diet_rows(eligible))
        except ValueError:
            rebound_diet_rows = []
        if rebound_diet_rows:
            player_rebound_diet = {"base": "rebound_types", "rows": rebound_diet_rows}
        result = LedgerMaterialization(
            season=canonical_season,
            as_of=as_of,
            traditional_opponent=traditional,
            assist_locations=assists,
            player_per36=per36,
            season_window=season_window,
            l15_window=l15_window,
            assist_location_season=assist_season,
            assist_location_l15=assist_l15,
            player_assist_diet=player_assist_diet,
            rebound_type_season=rebound_season,
            rebound_type_l15=rebound_l15,
            player_rebound_diet=player_rebound_diet,
        )
        retrieved_at = self.clock()
        player_game_logs = tuple(row for game in eligible for row in player_game_log_rows(game))
        publication_specs = [
            ("player_game_logs", player_game_logs, "season", 0, season_status, season_reason),
            ("traditional_opponent_season", season_window.teams, "season", 0, season_status, season_reason),
            ("traditional_opponent_l15", l15_window.teams, "rolling_games", 15, l15_status, l15_reason),
            ("player_per36", per36, "season", 0, season_status, season_reason),
            ("team_matchups_season", season_window.teams, "season", 0, season_status, season_reason),
            ("team_matchups_l15", l15_window.teams, "rolling_games", 15, l15_status, l15_reason),
        ]
        publication_specs.extend(
            (
                (
                    "assist_locations_season",
                    assist_season.teams if assist_season is not None else (),
                    "season",
                    0,
                    season_status if assist_season is not None else "unavailable",
                    season_reason if assist_season is not None else "assist_location_evidence_incomplete",
                ),
                (
                    "assist_locations_l15",
                    assist_l15.teams if assist_l15 is not None else (),
                    "rolling_games",
                    15,
                    l15_status if assist_l15 is not None else "unavailable",
                    l15_reason if assist_l15 is not None else "assist_location_evidence_incomplete",
                ),
                (
                    "player_assist_locations",
                    player_assist_diet if player_assist_diet is not None else {},
                    "season",
                    0,
                    season_status if player_assist_diet is not None else "unavailable",
                    season_reason
                    if player_assist_diet is not None
                    else "assist_location_evidence_incomplete",
                ),
                (
                    "rebound_types_season",
                    rebound_season.teams if rebound_season is not None else (),
                    "season",
                    0,
                    season_status if rebound_season is not None else "unavailable",
                    season_reason if rebound_season is not None else "rebound_type_evidence_incomplete",
                ),
                (
                    "rebound_types_l15",
                    rebound_l15.teams if rebound_l15 is not None else (),
                    "rolling_games",
                    15,
                    l15_status if rebound_l15 is not None else "unavailable",
                    l15_reason if rebound_l15 is not None else "rebound_type_evidence_incomplete",
                ),
                (
                    "player_rebound_types",
                    player_rebound_diet if player_rebound_diet is not None else {},
                    "season",
                    0,
                    season_status if player_rebound_diet is not None else "unavailable",
                    season_reason if player_rebound_diet is not None else "rebound_type_evidence_incomplete",
                ),
            )
        )
        if candidate_stream_keys is not None:
            publication_specs = [spec for spec in publication_specs if spec[0] in candidate_stream_keys]
        publications = tuple(
            LedgerPublicationRecord(
                stream_key=stream_key,
                season=canonical_season,
                window_kind=window_kind,
                window_games=window_games,
                as_of=as_of,
                status=status,
                checksum=_payload_checksum(payload),
                game_count=len(
                    (l15_window if window_kind == "rolling_games" else season_window).governed_game_ids
                ),
                team_count=len((l15_window if window_kind == "rolling_games" else season_window).teams),
                retrieved_at=retrieved_at,
                reason=reason,
                payload=_payload_json(payload),
            )
            for stream_key, payload, window_kind, window_games, status, reason in publication_specs
        )
        publication_cutoff = None
        if self.publication_service is not None:
            # Metadata-only derivation is governed by its Eastern ``as_of``
            # date. Minting an immutable publication additionally requires the
            # exact manifest cutoff; fabricating UTC midnight would describe
            # the prior Eastern slate for part of every day.
            if cutoff is None or cutoff.tzinfo is None or slate_date_for_instant(cutoff) != as_of:
                raise LedgerMaterializationUnavailable(
                    "publication cutoff must be explicit, aware, and match " "the materialization date"
                )
            publication_cutoff = cutoff
        self.repository.publish_metadata_batch(
            publications,
            connection=session.connection() if session is not None else None,
        )
        if self.publication_service is not None:
            assert publication_cutoff is not None
            provenance = {game.source_observation_id: game.game_id for game in eligible}
            candidates = []
            if season_window.complete:
                candidates.extend(
                    (
                        ("player_game_logs", player_game_logs),
                        ("traditional_opponent_season", season_window.teams),
                        ("player_per36", per36),
                    )
                )
            if l15_window.complete:
                candidates.append(("traditional_opponent_l15", l15_window.teams))
            if season_window.complete and assist_season is not None:
                candidates.append(("assist_locations_season", assist_season.teams))
            if l15_window.complete and assist_l15 is not None:
                candidates.append(("assist_locations_l15", assist_l15.teams))
            if season_window.complete and player_assist_diet is not None:
                candidates.append(("player_assist_locations", player_assist_diet))
            if season_window.complete and rebound_season is not None:
                candidates.append(("rebound_types_season", rebound_season.teams))
            if l15_window.complete and rebound_l15 is not None:
                candidates.append(("rebound_types_l15", rebound_l15.teams))
            if season_window.complete and player_rebound_diet is not None:
                candidates.append(("player_rebound_types", player_rebound_diet))
            if candidate_stream_keys is not None:
                candidates = [candidate for candidate in candidates if candidate[0] in candidate_stream_keys]
            candidate_versions = {}
            batch = []
            corrected_provenance = (
                {
                    source_observation_id: game_id
                    for game_id, source_observation_id in (source_observation_ids_by_game or {}).items()
                }
                if recomposition_reason == "correction"
                else None
            )
            for stream_key, payload in candidates:
                encoded_payload = json.loads(_payload_json(payload))
                selected_game_ids = (
                    l15_window.governed_game_ids
                    if stream_key.endswith("_l15")
                    else season_window.governed_game_ids
                )
                provenance = {
                    (
                        source_observation_ids_by_game.get(game.game_id, game.source_observation_id)
                        if source_observation_ids_by_game is not None
                        else game.source_observation_id
                    ): game.game_id
                    for game in eligible
                    if game.game_id in selected_game_ids
                }
                publication_reason = recomposition_reason or "historical ledger rehearsal"
                if activate:
                    batch.append(
                        LedgerPublicationComposition(
                            stream_key=stream_key,
                            season=canonical_season,
                            cutoff=publication_cutoff,
                            payload=encoded_payload,
                            provenance=provenance,
                            reason=publication_reason,
                            manifest_id=manifest_id,
                            corrected_provenance=corrected_provenance,
                            composition_job_id=(composition_job_ids or {}).get(stream_key),
                        )
                    )
                else:
                    candidate_versions[stream_key] = self.publication_service.compose_inactive_ledger(
                        stream_key,
                        season=canonical_season,
                        cutoff=publication_cutoff,
                        payload=encoded_payload,
                        provenance=provenance,
                        reason=publication_reason,
                        corrected_provenance=corrected_provenance,
                        session=session,
                        manifest_id=manifest_id,
                    )
            if activate and batch:
                candidate_versions.update(
                    {
                        publication.stream_key: publication
                        for publication in self.publication_service.recompose_ledger_batch(
                            batch,
                            session=session,
                        )
                    }
                )
            parity_specs = (
                (
                    "player_game_logs",
                    "player_game_logs",
                    "legacy_rows",
                ),
                # Neither traditional_opponent window has a legacy diagnostic:
                # #199 dropped general_opponent_stats, and the L15 window never
                # had a counterpart.
                (
                    "traditional_opponent_season",
                    None,
                    None,
                ),
                (
                    "traditional_opponent_l15",
                    None,
                    None,
                ),
                ("player_per36", "player_per36", "legacy_per36_rows"),
            )
            for candidate_key, diagnostic_key, comparison_key in parity_specs:
                candidate = candidate_versions.get(candidate_key)
                if candidate is None:
                    continue
                if diagnostic_key is None or comparison_key is None:
                    report = _unavailable_parity_report(
                        canonical_season,
                        len(eligible),
                        candidate_key,
                        ValueError("legacy diagnostic has no equivalent window"),
                    )
                else:
                    try:
                        try:
                            diagnostic_rows = self.parity_reader.read(
                                diagnostic_key,
                                session=session,
                            )
                        except TypeError as error:
                            # Small injected diagnostic readers from older
                            # callers only accept the stream key.  Preserve
                            # that seam while the production reader uses the
                            # enclosing transaction's connection.
                            if "session" not in str(error):
                                raise
                            diagnostic_rows = self.parity_reader.read(diagnostic_key)
                        if comparison_key == "legacy_rows":
                            report = compare_ledger_to_legacy(
                                eligible,
                                diagnostic_rows,
                                season=canonical_season,
                            )
                        else:
                            report = compare_ledger_to_legacy(
                                eligible,
                                None,
                                season=canonical_season,
                                **{comparison_key: diagnostic_rows},
                            )
                    except (KeyError, RuntimeError, ValueError) as error:
                        report = _unavailable_parity_report(
                            canonical_season,
                            len(eligible),
                            diagnostic_key,
                            error,
                        )
                record_kwargs = {
                    "cutoff": publication_cutoff,
                    "report": report,
                    "publication_id": candidate.publication_id,
                    "payload_checksum": candidate.checksum,
                }
                if session is not None:
                    record_kwargs["session"] = session
                self.parity_repository.record(candidate_key, **record_kwargs)
        return result


class LedgerCorrectionQueue:
    """Atomically enqueue every derived slice invalidated by a correction."""

    STREAMS = (
        "player_game_logs",
        "traditional_opponent_season",
        "traditional_opponent_l15",
        "assist_locations_season",
        "assist_locations_l15",
        "player_per36",
        "player_assist_locations",
        "rebound_types_season",
        "rebound_types_l15",
        "player_rebound_types",
    )
    STREAM_ORDER: ClassVar[dict[str, int]] = {stream: index for index, stream in enumerate(STREAMS)}

    def __init__(
        self,
        *,
        clock=None,
        require_governance: bool = False,
        streams: Iterable[str] | None = None,
        manifest_id: str | None = None,
    ) -> None:
        self.clock = clock or (lambda: datetime.now(UTC))
        self.require_governance = require_governance
        #: A requeue recomposes evidence already accepted under one named
        #: manifest, whatever its status and collection deadline; only new
        #: acceptance needs the latest active, unexpired one.
        self.manifest_id = manifest_id
        selected = set(self.STREAMS if streams is None else streams)
        unknown = selected - set(self.STREAMS)
        if unknown:
            raise ValueError(f"not ledger-composed streams: {sorted(unknown)}")
        #: Streams this queue enqueues, in the one lock order every writer uses.
        self.enqueued_streams = tuple(stream for stream in self.STREAMS if stream in selected)

    def __call__(self, connection: Connection, game: CanonicalGame) -> None:
        table = CompositionJob.__table__
        now = self.clock()
        is_correction = bool(connection.info.get("canonical_game_ledger_replacement", False))
        affected_team_ids = sorted({fact.team_id for fact in game.team_facts})
        recomposition_reason = "correction" if is_correction else "initial_acceptance"
        manifest_query = select(CollectionManifest).where(
            CollectionManifest.season == game.season,
        )
        if self.manifest_id is not None:
            manifest_query = manifest_query.where(CollectionManifest.manifest_id == self.manifest_id)
        else:
            manifest_query = manifest_query.where(
                CollectionManifest.status == "active",
                CollectionManifest.collect_before > now,
            )
        manifest = (
            connection.execute(manifest_query.order_by(CollectionManifest.cutoff.desc()).limit(1))
            .mappings()
            .one_or_none()
        )
        valid_manifest = manifest is not None and (
            "canonical_game_ledger" in set(json.loads(manifest["scopes"]))
            and 1 in set(json.loads(manifest["accepted_versions"]))
        )
        if not valid_manifest:
            if self.require_governance:
                raise LedgerMaterializationUnavailable("active manifest cutoff is required")
            cutoff = datetime.combine(now.date(), datetime.min.time(), UTC)
        else:
            cutoff = manifest["cutoff"]
        # Every writer takes stream rows in this one order.  The runtime uses
        # the same mapping when it acquires PostgreSQL row locks; keeping the
        # enqueue traversal derived from the mapping prevents two correction
        # writers from taking the stream locks in opposite orders.
        stream_order = tuple(
            stream
            for stream, _ in sorted(self.STREAM_ORDER.items(), key=lambda item: item[1])
            if stream in self.enqueued_streams
        )
        for stream_key in stream_order:
            existing_statement = select(
                table.c.job_id,
                table.c.status,
                table.c.generation,
                table.c.cutoff,
                table.c.affected_team_ids,
                table.c.source_observation_ids,
                table.c.trigger_game_id,
                table.c.trigger_game_ids,
                table.c.ledger_checksum,
                table.c.ledger_evidence,
                table.c.recomposition_reason,
            ).where(
                table.c.stream_key == stream_key,
                table.c.season == game.season,
            )
            if connection.dialect.name == "postgresql":
                existing_statement = existing_statement.with_for_update()
            existing_rows = connection.execute(existing_statement).mappings().all()
            existing = next(
                (row for row in existing_rows if _cutoffs_equal(row["cutoff"], cutoff)),
                None,
            )
            if existing is not None:
                previously_succeeded = existing["status"] == "succeeded"
                previous_game_ids = _stored_trigger_game_ids(
                    existing["trigger_game_ids"], existing["trigger_game_id"]
                )
                previous_source_ids = _json_values(existing["source_observation_ids"])
                previous_evidence = _stored_evidence(
                    existing["ledger_evidence"],
                    game_ids=previous_game_ids,
                    fallback_checksum=existing["ledger_checksum"],
                )
                previous_lineage = _stored_lineage(
                    connection,
                    evidence=previous_evidence,
                    source_observation_ids=previous_source_ids,
                    cutoff=cutoff,
                    reason=str(existing["recomposition_reason"] or "initial_acceptance"),
                )
                current_lineage = LedgerLineage.single(
                    game_id=game.game_id,
                    source_observation_id=str(game.source_observation_id),
                    ledger_checksum=game.checksum,
                    cutoff=cutoff,
                    reason=recomposition_reason,
                    accepted_at=(
                        _observation_accepted_at(
                            connection,
                            (str(game.source_observation_id),),
                            game.game_id,
                        )
                        or game.retrieved_at
                    ),
                )
                evidence = {item.game_id: item.ledger_checksum for item in current_lineage.evidence}
                previous_team_ids = {
                    int(team_id)
                    for team_id in _json_values(existing["affected_team_ids"])
                    if str(team_id).isdigit()
                }
                merged_team_ids = sorted(
                    {
                        *previous_team_ids,
                        *affected_team_ids,
                    }
                )
                lineage = previous_lineage
                trigger_game_ids = lineage.game_ids
                trigger_game_id = lineage.game_ids[0] if len(lineage.game_ids) == 1 else None
                if previously_succeeded and recomposition_reason == "correction":
                    # A completed job's lineage describes the publication
                    # that already ran.  A later correction must invalidate
                    # only its new game/team target; queued coalescing still
                    # unions all work that has not been composed yet.
                    lineage = current_lineage
                    trigger_game_ids = (game.game_id,)
                    trigger_game_id = game.game_id
                    merged_team_ids = affected_team_ids
                    evidence = {game.game_id: game.checksum}
                else:
                    # A queued/failed job contains only work that has not yet
                    # composed.  Merge it by game identity, never by the
                    # incidental order of parallel arrays in legacy rows.
                    lineage = previous_lineage.merge(current_lineage)
                    evidence = {item.game_id: item.ledger_checksum for item in lineage.evidence}
                    trigger_game_ids = lineage.game_ids
                    trigger_game_id = lineage.game_ids[0] if len(lineage.game_ids) == 1 else None
                connection.execute(
                    update(table)
                    .where(table.c.job_id == existing["job_id"])
                    .values(
                        status="queued",
                        attempts=0,
                        manifest_id=manifest["manifest_id"] if manifest is not None else None,
                        updated_at=now,
                        last_error=None,
                        trigger_game_ids=json.dumps(trigger_game_ids, separators=(",", ":")),
                        trigger_game_id=trigger_game_id,
                        affected_team_ids=json.dumps(merged_team_ids, separators=(",", ":")),
                        source_observation_ids=json.dumps(
                            lineage.source_observation_ids,
                            separators=(",", ":"),
                        ),
                        recomposition_reason=lineage.recomposition_reason,
                        ledger_checksum=(
                            next(iter(evidence.values()))
                            if len(evidence) == 1
                            else LedgerLineage.evidence_checksum(dict(sorted(evidence.items())))
                        ),
                        game_set_checksum=lineage.game_set_checksum,
                        ledger_evidence=json.dumps(
                            dict(sorted(evidence.items())),
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        generation=(table.c.generation + 1),
                        claimed_generation=None,
                    )
                )
            else:
                connection.execute(
                    insert(table).values(
                        job_id=str(uuid4()),
                        stream_key=stream_key,
                        manifest_id=manifest["manifest_id"] if manifest is not None else None,
                        season=game.season,
                        cutoff=cutoff,
                        status="queued",
                        attempts=0,
                        created_at=now,
                        updated_at=now,
                        last_error=None,
                        trigger_game_ids=json.dumps([game.game_id], separators=(",", ":")),
                        trigger_game_id=game.game_id,
                        affected_team_ids=json.dumps(affected_team_ids, separators=(",", ":")),
                        source_observation_ids=json.dumps(
                            [str(game.source_observation_id)], separators=(",", ":")
                        ),
                        recomposition_reason=recomposition_reason,
                        ledger_checksum=game.checksum,
                        game_set_checksum=LedgerLineage.single(
                            game_id=game.game_id,
                            source_observation_id=str(game.source_observation_id),
                            ledger_checksum=game.checksum,
                            cutoff=cutoff,
                            reason=recomposition_reason,
                        ).game_set_checksum,
                        ledger_evidence=json.dumps({game.game_id: game.checksum}, separators=(",", ":")),
                        generation=1,
                        claimed_generation=None,
                    )
                )


def requeue_ledger_streams(
    repository,
    season: str,
    streams: Iterable[str],
    *,
    clock=None,
) -> int:
    """Queue a fresh composition of ``streams`` over every stored game of a season.

    Backfilling a ledger-derived column (``usage_pct``) changes no game
    checksum and accepts no observation, so reconciliation sees every succeeded
    job as current and composes nothing.  This is the explicit operator step
    that says "these stored facts changed": it runs each game through the same
    queue an accepted game uses, in one transaction, under the newest manifest
    the stored games' evidence was accepted under, which then governs the
    composition at its cutoff (it refuses evidence without a manifest, or two
    manifests sharing that cutoff; their status and collection deadlines are
    irrelevant to recomposing evidence already accepted).  The streams' jobs go back to
    ``queued`` with the games' current lineage, and ``compose_queued`` then
    publishes a new version only if the composed payload differs from the
    active one, so a rerun is harmless.  Returns the number of games queued.
    """

    selected = tuple(streams)
    games_table = CanonicalGameLedgerGame.__table__
    jobs = CompositionJob.__table__
    queued = 0
    with repository.engine.begin() as connection:
        # Serialize with corrections BEFORE reading the snapshot, in their lock
        # order (game rows, then job rows).  A correction in flight either
        # commits first, so the games read below are its result, or waits for
        # this transaction and re-queues on top of it.  The no-op job UPDATE
        # also takes SQLite's write lock, which has no row locks.
        if connection.dialect.name == "postgresql":
            connection.execute(
                select(games_table.c.game_id).where(games_table.c.season == season).with_for_update()
            ).all()
        connection.execute(
            update(jobs)
            .where(jobs.c.season == season, jobs.c.stream_key.in_(selected))
            .values(updated_at=jobs.c.updated_at)
        )
        # Recompose under the newest night that accepted any stored game, not
        # the latest active manifest: after a manifest rollover the stored
        # games may rest only on the superseded one.
        manifest_ids = set(
            connection.execute(
                select(CollectionObservation.manifest_id)
                .join(
                    games_table,
                    games_table.c.source_observation_id == CollectionObservation.observation_id,
                )
                .where(games_table.c.season == season)
                .distinct()
            ).scalars()
        )
        manifests = {
            row.manifest_id: row
            for row in connection.execute(
                select(CollectionManifest.manifest_id, CollectionManifest.cutoff).where(
                    CollectionManifest.manifest_id.in_(tuple(key for key in manifest_ids if key))
                )
            )
        }
        newest = max((row.cutoff for row in manifests.values()), default=None)
        composing = [row.manifest_id for row in manifests.values() if row.cutoff == newest]
        if None in manifest_ids or len(manifests) != len(manifest_ids) or len(composing) != 1:
            raise LedgerMaterializationUnavailable(
                "the stored games' accepted evidence must name one newest manifest"
            )
        queue = LedgerCorrectionQueue(
            clock=clock,
            require_governance=True,
            streams=selected,
            manifest_id=str(composing[0]),
        )
        game_ids = tuple(summary.game_id for summary in repository.list_games(season, connection=connection))
        for start in range(0, len(game_ids), 25):
            batch = repository.get_games(game_ids[start : start + 25], connection=connection)
            for game in batch:
                if game is not None:
                    queue(connection, game)
                    queued += 1
    return queued


def _observation_accepted_at(
    connection: Connection,
    source_observation_ids: Iterable[str],
    game_id: str,
) -> datetime | None:
    ids = tuple(sorted({str(item) for item in source_observation_ids if str(item)}))
    if not ids:
        return None
    rows = connection.execute(
        select(
            CollectionObservation.observation_id,
            CollectionObservation.scope,
            CollectionObservation.accepted_at,
            CollectionObservation.retrieved_at,
        ).where(CollectionObservation.observation_id.in_(ids))
    ).mappings()
    accepted = []
    for row in rows:
        try:
            scope = json.loads(row["scope"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(scope, Mapping) or str(scope.get("game_id") or "") != str(game_id):
            continue
        accepted.append(row["accepted_at"] or row["retrieved_at"])
    return max(accepted) if accepted else None


def _payload_checksum(payload: object) -> str:
    encoded = _payload_json(payload).encode()
    return hashlib.sha256(encoded).hexdigest()


def _payload_json(payload: object) -> str:
    return json.dumps(
        payload,
        default=_json_default,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _game_set_checksum(game_ids: Iterable[str]) -> str:
    """Hash a deterministic exact game-id set for correction diagnostics."""

    return hashlib.sha256(
        json.dumps(sorted(set(str(game_id) for game_id in game_ids)), separators=(",", ":")).encode()
    ).hexdigest()


def _json_values(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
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


def _stored_trigger_game_ids(
    plural_value: str | None,
    singular_value: str | None,
) -> tuple[str, ...]:
    """Read plural lineage while safely falling back to legacy singular data."""

    plural = _json_values(plural_value)
    if plural:
        return tuple(sorted(set(plural)))
    singular = str(singular_value) if singular_value else ""
    return (singular,) if singular else ()


def _stored_evidence(
    value: str | None,
    *,
    game_ids: tuple[str, ...],
    fallback_checksum: str | None,
) -> dict[str, str]:
    """Decode keyed evidence and recover one old scalar checksum safely."""

    try:
        parsed = json.loads(value) if value else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        parsed = {}
    if isinstance(parsed, Mapping):
        evidence = {
            str(game_id): str(checksum)
            for game_id, checksum in parsed.items()
            if isinstance(game_id, (str, int))
            and isinstance(checksum, (str, int))
            and str(game_id)
            and str(checksum)
        }
        if evidence:
            return dict(sorted(evidence.items()))
    if len(game_ids) == 1 and fallback_checksum:
        return {game_ids[0]: str(fallback_checksum)}
    return {}


def _stored_lineage(
    connection: Connection,
    *,
    evidence: Mapping[str, str],
    source_observation_ids: Iterable[str],
    cutoff: datetime,
    reason: str,
) -> LedgerLineage:
    """Rebuild keyed lineage without pairing parallel legacy arrays.

    Older composition rows stored game IDs, checksums, and source IDs in
    separate arrays.  Their ordering is not an identity contract: correcting
    game A must never make game B inherit A's checksum merely because the
    arrays happen to have the same length.  Accepted observation scopes are
    the authoritative source-to-game binding; genuinely unbound legacy IDs
    remain audit IDs without an invented game association.
    """

    source_ids = tuple(sorted({str(value) for value in source_observation_ids if str(value)}))
    rows = (
        connection.execute(
            select(
                CollectionObservation.observation_id,
                CollectionObservation.scope,
                CollectionObservation.accepted_at,
                CollectionObservation.retrieved_at,
            ).where(CollectionObservation.observation_id.in_(source_ids))
        )
        .mappings()
        .all()
        if source_ids
        else ()
    )
    by_game: dict[str, list[tuple[datetime | None, str]]] = {}
    for row in rows:
        try:
            scope = json.loads(row["scope"] or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        game_id = str(scope.get("game_id") or "") if isinstance(scope, Mapping) else ""
        observation_id = str(row["observation_id"] or "")
        if not game_id or not observation_id:
            continue
        accepted_at = row["accepted_at"] or row["retrieved_at"]
        if accepted_at is not None:
            accepted_at = accepted_at if accepted_at.tzinfo is not None else accepted_at.replace(tzinfo=UTC)
            accepted_at = accepted_at.astimezone(UTC)
        by_game.setdefault(game_id, []).append((accepted_at, observation_id))

    entries: list[LedgerEvidence] = []
    for game_id, checksum in sorted(evidence.items()):
        candidates = by_game.get(str(game_id), [])
        if candidates:
            source, accepted_at = max(
                ((observation_id, accepted_at) for accepted_at, observation_id in candidates),
                key=lambda item: (
                    item[1] is not None,
                    item[1] or datetime.min.replace(tzinfo=UTC),
                    item[0],
                ),
            )
        else:
            source = ""
            accepted_at = None
        entries.append(
            LedgerEvidence(
                str(game_id),
                str(checksum),
                source,
                accepted_at,
            )
        )

    # Keep every legacy source ID in the lineage's audit set, but do not
    # invent a game binding when its scope is absent or malformed.  Pairing an
    # unbound source with a game by array position would let one game's
    # checksum travel with another game's correction.
    return LedgerLineage._from_parts(
        tuple(entries),
        cutoff=cutoff,
        reason=reason,
        source_ids=source_ids,
    )


def _cutoffs_equal(left, right: datetime) -> bool:
    """Compare typed and legacy SQLite timestamp encodings equivalently."""

    def normalize(value):
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return value
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=UTC)
            return value.astimezone(UTC)
        return value

    return normalize(left) == normalize(right)


def _json_default(value: object) -> object:
    if hasattr(value, "__dataclass_fields__"):
        from dataclasses import asdict

        return asdict(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, tuple):
        return list(value)
    raise TypeError(f"cannot serialize {type(value).__name__}")


def _unavailable_parity_report(
    season: str,
    game_count: int,
    diagnostic_key: str,
    error: Exception,
) -> LedgerParityReport:
    return LedgerParityReport(
        season=season,
        game_count=game_count,
        compared_count=0,
        differences=(
            SemanticDifference(
                identity=diagnostic_key,
                field="diagnostic",
                ledger_value="candidate_persisted",
                legacy_value=None,
                classification=f"diagnostic_unavailable:{type(error).__name__}",
            ),
        ),
        adjudication_required=True,
    )


# Friendly aliases for callers that describe this seam as composition rather
# than materialization.
LedgerCompositionService = LedgerMaterializationService


__all__ = [
    "LedgerCompositionService",
    "LedgerCorrectionQueue",
    "LedgerMaterialization",
    "LedgerMaterializationService",
    "LedgerMaterializationUnavailable",
    "requeue_ledger_streams",
]
