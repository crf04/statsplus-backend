"""Application dependency assembly and request-time access."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from logging import getLogger
from pathlib import Path
from typing import Any

from flask import current_app
from sqlalchemy import inspect
from sqlalchemy.engine import Engine

from app.config.settings import ConfigurationError, RuntimeSettings
from app.providers.registry import (
    DFSProviderRuntime,
    ProviderRegistryError,
    build_dfs_provider,
    dfs_provider_live_max_ages,
    dfs_provider_names,
)


@dataclass(frozen=True, slots=True)
class ApplicationDependencies:
    """Runtime objects constructed once for one Flask application."""

    settings: RuntimeSettings
    engine: Engine
    redis_client: Any
    nba_stats_provider: Any
    pbp_stats_provider: Any
    dfs_providers: dict[str, Any]
    dfs_board_service: Any
    game_service: Any
    slate_service: Any
    matchup_service: Any
    matchup_selection_service: Any
    player_service: Any
    team_service: Any
    data_service: Any
    data_refresh_jobs_service: Any
    athlete_catalog_service: Any | None
    provider_health_service: Any
    nl_service: Any
    user_service: Any
    next_opponent_service: Any | None = None
    dfs_snapshot_cache: Any | None = None
    statistic_catalog: Any | None = None
    comparison_board_service: Any | None = None
    dfs_board_response_service: Any | None = None
    athlete_mapping_repository: Any | None = None
    athlete_resolver: Any | None = None
    event_catalog_service: Any | None = None
    event_mapping_repository: Any | None = None
    event_resolver: Any | None = None
    player_diet_service: Any | None = None
    pbp_game_logs_provider: Any | None = None
    nba_live_data_provider: Any | None = None
    game_logs_source: Any | None = None
    slate_edges_service: Any | None = None
    injury_listing_service: Any | None = None
    injury_refresh_service: Any | None = None
    collector_tokens: Any | None = None
    collection_control: Any | None = None
    observation_ingestion: Any | None = None
    publication_service: Any | None = None
    collection_operations: Any | None = None
    canonical_game_ledger_repository: Any | None = None
    ledger_materialization_service: Any | None = None
    ledger_backfill_service: Any | None = None
    ledger_matchup_materialization_service: Any | None = None
    publication_reader: Any | None = None
    projection_archive: Any | None = None
    projection_recorder: Any | None = None
    projection_player_pool_reader: Any | None = None
    projection_collection_coordinator: Any | None = None
    target_resolution_service: Any | None = None
    target_backtest_service: Any | None = None
    target_preview_service: Any | None = None
    diet_baselines_service: Any | None = None
    target_season_minutes_service: Any | None = None
    research_activity_service: Any | None = None
    usage_event_service: Any | None = None
    report_service: Any | None = None
    minutes_slate_service: Any | None = None
    watchlist_service: Any | None = None
    on_off_service: Any | None = None
    rotation_repository: Any | None = None
    rotation_service: Any | None = None
    player_season_stats_service: Any | None = None
    rotation_collection_service: Any | None = None
    player_tracking_collection_service: Any | None = None
    injury_scenario_service: Any | None = None
    slate_board_service: Any | None = None


logger = getLogger(__name__)


def _warn_on_redis_eviction_policy(redis_client: Any) -> None:
    """Warn once at startup when Redis cannot honor the result cache's TTLs.

    Evicting a keyed entry is only ever a cold recompute, so the expected
    policy is ``allkeys-lru`` with ``maxmemory`` above 0: an operator who
    left ``noeviction`` or ``maxmemory 0`` gets one WARNING naming the
    configuration, not a failed startup.  Production's Railway Redis image
    regenerates redis.conf on every boot from ``MAXMEMORY_MB`` and
    ``MAXMEMORY_POLICY``, so those service variables are where to change it.
    A Redis that refuses CONFIG is tolerated silently.
    """

    try:
        # Two single-pattern CONFIG GETs: a multi-pattern form errors on
        # Redis < 7 and would silently lose the warning.  The per-setting
        # decode runs inside the try, so an unexpected answer is tolerated
        # like a refracting server, never a failed startup.
        config = {}
        for setting in ("maxmemory-policy", "maxmemory"):
            config.update(redis_client.config_get(setting) or {})
        items = {
            (key if isinstance(key, str) else key.decode("utf-8")): (
                value if isinstance(value, str) else value.decode("utf-8")
            )
            for key, value in config.items()
        }
    except Exception:
        return
    policy = items.get("maxmemory-policy")
    maxmemory = items.get("maxmemory")
    if policy == "allkeys-lru" and str(maxmemory) not in {"0", ""}:
        return
    logger.warning(
        "Redis eviction policy does not match the expected configuration: "
        "expected maxmemory-policy=allkeys-lru and maxmemory > 0, got "
        "maxmemory-policy=%s maxmemory=%s; cache fills may fail writes or "
        "evict entries the TTLs would otherwise clear",
        policy,
        maxmemory,
    )


def build_dependencies(
    settings: RuntimeSettings,
    *,
    statistic_catalog_path: str | Path | None = None,
    statistic_catalog_loader: Callable[[str | Path], Any] | None = None,
) -> ApplicationDependencies:
    """Construct the complete request dependency graph for one application."""

    from app.models.closing_lines import ClosingLine
    from app.providers.dfs import NBAMarketQuery
    from app.providers.nba_injury_report import NBAInjuryReportProvider
    from app.providers.nba_live_data import NBALiveDataBoxscoreAdapter
    from app.providers.nba_stats import NBAStatsAdapter
    from app.providers.nba_tracking import NBATrackingProvider
    from app.providers.pbp_game_logs import PBPGameLogAdapter
    from app.providers.pbp_stats import PBPStatsAdapter
    from app.services.athlete_catalog_service import (
        AthleteCatalogReader,
        AthleteCatalogService,
    )
    from app.services.closing_lines import ClosingLineReader
    from app.services.collection_control import (
        CollectionControlService,
        CollectionOperationsService,
        CollectorTokenService,
        EmailAlertAdapter,
        ObservationIngestionService,
        PublicationService,
    )
    from app.services.comparison_board import ComparisonBoardService
    from app.services.data_service import DataService
    from app.services.dfs_board import DFSBoardService
    from app.services.dfs_board_response import DFSBoardResponseService
    from app.services.dfs_snapshot_cache import (
        ProviderSnapshotCache,
        ProviderSnapshotCacheCoordinator,
    )
    from app.services.diet_baselines import DietBaselinesService
    from app.services.game_context import GameContextRepository
    from app.services.game_service import GameService
    from app.services.injury_scenarios import InjuryScenarioService
    from app.services.injury_snapshot_repository import InjurySnapshotRepository
    from app.services.job_service import build_data_refresh_job_service
    from app.services.lineup_segment_repository import LineupSegmentRepository
    from app.services.llm_budget import LLMDailyBudget
    from app.services.matchup import MatchupService
    from app.services.matchup_injuries import MatchupInjuryService, StoredMatchupInjuryReader
    from app.services.matchup_reuse import (
        ComposedMatchupCache,
        PublicationSnapshotReuse,
    )
    from app.services.matchup_selection import MatchupSelectionService
    from app.services.matchup_snapshot import capture_matchup_labels
    from app.services.minutes_slates import MinutesSlateService
    from app.services.nl_service import NLService
    from app.services.on_off import OnOffService
    from app.services.player_archetype_repository import PlayerArchetypeRepository
    from app.services.player_diet import PlayerDietService
    from app.services.player_game_log_repository import PlayerGameLogRepository
    from app.services.player_season_stats import PlayerSeasonStatsRepository, PlayerSeasonStatsService
    from app.services.player_service import PlayerProfileReader, PlayerService
    from app.services.player_tracking_collection import PlayerTrackingCollectionService
    from app.services.player_tracking_repository import PlayerTrackingRepository
    from app.services.projection_archive import (
        LatestProjectionPlayerPoolReader,
        ProjectionArchive,
        ProjectionArchiveReadScope,
        ProjectionRecordingService,
        ProjectionSelectionPlayerPoolReader,
        require_projection_archive_schema,
    )
    from app.services.provider_health_service import ProviderHealthService
    from app.services.reports import ReportService
    from app.services.research_activity import ResearchActivityService
    from app.services.rotation_collection import RotationCollectionService
    from app.services.rotation_repository import RotationRepository
    from app.services.rotation_service import RotationService
    from app.services.slate_edges import SlateEdgesService
    from app.services.slate_service import SlateService
    from app.services.statistic_catalog import StatisticCatalog
    from app.services.stats_freshness_repository import StatsFreshnessRepository
    from app.services.target_backtest import TargetBacktestService
    from app.services.target_preview import TargetPreviewService
    from app.services.target_resolution import TargetResolutionService
    from app.services.target_season_minutes import TargetSeasonMinutesService
    from app.services.team_filter_rankings import TeamFilterRankingService
    from app.services.team_lineups import TeamLineupRepository
    from app.services.team_matchup_query import TeamMatchupQueryService
    from app.services.team_matchup_repository import TeamMatchupRepository
    from app.services.team_service import TeamService
    from app.services.usage_events import UsageEventService
    from app.services.user_service import UserService
    from app.services.watchlist import WatchlistService
    from app.utils.cache_config import get_redis_client
    from app.utils.db import get_engine, is_demo_database_url
    from app.utils.rate_limit import build_storage

    # Load the reviewed statistic definitions before constructing providers.
    # This keeps schema failures at the app-factory boundary and avoids any
    # route-import or request-time catalog side effects.
    if statistic_catalog_loader is not None and statistic_catalog_path is None:
        statistic_catalog = statistic_catalog_loader(StatisticCatalog.DEFAULT_PATH)
    elif statistic_catalog_loader is not None:
        statistic_catalog = statistic_catalog_loader(statistic_catalog_path)
    elif statistic_catalog_path is not None:
        statistic_catalog = StatisticCatalog.load(statistic_catalog_path)
    else:
        statistic_catalog = StatisticCatalog.load_default()
    if not isinstance(statistic_catalog, StatisticCatalog):
        raise TypeError("statistic catalog loader must return a StatisticCatalog")

    engine = get_engine(settings)
    demo_database = is_demo_database_url(settings.database.url)
    if demo_database and settings.features.projection_archive_read_enabled:
        raise ConfigurationError("PROJECTION_ARCHIVE_READ_ENABLED cannot use the read-only demo database")
    if settings.features.projection_archive_read_enabled:
        require_projection_archive_schema(engine)
    collector_tokens = collection_control = observation_ingestion = publication_service = (
        collection_operations
    ) = None
    publication_reader = None
    write_fence = None
    l15_expectation_resolver = None
    publication_write_capability = None
    canonical_game_ledger_repository = ledger_materialization_service = ledger_backfill_service = None
    ledger_matchup_materialization_service = None
    if not demo_database:
        # The signing secret is deployment-only.  A process-local key keeps
        # local development credential-free; production should inject one.
        signing_secret = settings.auth.collector_signing_secret
        collector_tokens = CollectorTokenService(
            engine, environment=settings.environment, signing_secret=signing_secret
        )
        collection_control = CollectionControlService(engine, environment=settings.environment)
        from app.services.ledger_runtime import ActiveManifestLedgerGovernanceReader

        l15_expectation_resolver = ActiveManifestLedgerGovernanceReader(engine)
        publication_service = PublicationService(
            engine,
            l15_expectation_resolver=l15_expectation_resolver,
        )
        from app.services.database_first_activation import DatabaseFirstPublicationReader, LegacyWriteFence

        publication_reader = DatabaseFirstPublicationReader(engine, season_candidates=publication_service)
        write_fence = LegacyWriteFence(engine)
        from app.services.traditional_opponent_publications import (
            TRADITIONAL_OPPONENT_FAMILY,
        )
        from app.services.traditional_opponent_rebuild import (
            TraditionalOpponentRebuildService,
        )

        collection_operations = CollectionOperationsService(
            engine,
            publication_service=publication_service,
            collection_control=collection_control,
            collector_tokens=collector_tokens,
            alert_adapter=EmailAlertAdapter(),
            l15_expectation_resolver=l15_expectation_resolver,
            publication_rebuilds={
                TRADITIONAL_OPPONENT_FAMILY: TraditionalOpponentRebuildService(
                    engine, publication_service=publication_service
                ),
            },
        )
        publication_write_capability = publication_service.governed_publication_write_capability()
        if inspect(engine).has_table("publication_streams"):
            publication_service.register_default_streams()
        observation_ingestion = ObservationIngestionService(
            engine,
            publication_service=publication_service,
            collection_control=collection_control,
            min_event_catalog_games=collection_control.min_event_catalog_games,
            min_event_catalog_teams=collection_control.min_event_catalog_teams,
            min_athlete_catalog_identities=collection_control.min_athlete_catalog_identities,
        )
    injury_snapshot_repository = None if demo_database else InjurySnapshotRepository(engine)
    redis_client = get_redis_client(settings) if settings.cache.enabled else None
    if redis_client is not None:
        _warn_on_redis_eviction_policy(redis_client)
    nba_stats_provider = NBAStatsAdapter(settings=settings)
    pbp_stats_provider = PBPStatsAdapter(settings=settings)
    pbp_game_logs_provider = PBPGameLogAdapter(settings=settings)
    nba_live_data_provider = NBALiveDataBoxscoreAdapter(settings=settings)
    injury_provider = (
        NBAInjuryReportProvider(settings=settings)
        if settings.features.injury_report_enabled and injury_snapshot_repository is not None
        else None
    )

    dfs_providers: dict[str, Any] = {}
    cached_dfs_providers: dict[str, Any] = {}
    # Every enabled provider can be in flight at once, so the collector board
    # never queues a slow provider behind the others.
    dfs_provider_slots = max(1, len(settings.providers.dfs_enabled_providers))
    dfs_snapshot_cache = ProviderSnapshotCacheCoordinator(max_workers=dfs_provider_slots)
    dfs_runtime = DFSProviderRuntime(
        connect_timeout_seconds=settings.providers.dfs_provider_connect_timeout_seconds,
        read_timeout_seconds=settings.providers.dfs_provider_read_timeout_seconds,
        detail_concurrency=settings.providers.dfs_dabble_detail_concurrency,
    )
    for provider_name in settings.providers.dfs_enabled_providers:
        # The registry is the only authority on which providers exist and how
        # they are built, so a name it does not admit -- or a registration whose
        # adapter is not the shared snapshot seam -- stops this process here
        # rather than failing at the first collection run.
        try:
            provider = build_dfs_provider(provider_name, dfs_runtime)
        except ProviderRegistryError as error:
            raise ConfigurationError(str(error)) from error
        dfs_providers[provider_name] = provider
        cached_dfs_providers[provider_name] = ProviderSnapshotCache(
            provider,
            provider_name=provider_name,
            redis_client=redis_client,
            enabled=settings.cache.enabled and redis_client is not None,
            fresh_seconds=settings.providers.dfs_cache_fresh_seconds_for(provider_name),
            stale_if_error_seconds=settings.providers.dfs_cache_stale_if_error_seconds_for(provider_name),
            coordinator=dfs_snapshot_cache,
        )

    game_service = None
    # One Season publication read seam serves both the game-log Team Filters
    # and the Team Profile categories, so neither can reach a provider client.
    season_rankings = (
        TeamFilterRankingService(
            publication_reader,
            governance_resolver=l15_expectation_resolver,
        )
        if publication_reader is not None
        else None
    )
    # The reader every published read resolves its default season through
    # (app/services/research_season.py), absent before the pointer schema exists.
    research_publications = (
        publication_reader
        if publication_reader is not None and inspect(engine).has_table("publication_pointers")
        else None
    )
    team_service = TeamService(
        settings=settings,
        publication_reader=research_publications,
        season_publications=season_rankings,
    )
    stats_freshness_repository = StatsFreshnessRepository(engine)
    data_service = DataService(
        engine,
        settings=settings,
        pbp_provider=pbp_stats_provider,
        nba_stats_provider=nba_stats_provider,
        stats_freshness=stats_freshness_repository,
        write_fence=write_fence,
    )
    provider_health_service = ProviderHealthService(
        engine,
        settings=settings,
        nba_stats=nba_stats_provider,
        pbp_stats=pbp_stats_provider,
    )
    athlete_catalog_service = None
    athlete_mapping_repository = None
    athlete_resolver = None
    event_catalog_service = None
    event_mapping_repository = None
    event_resolver = None
    player_diet_service = None
    # The demo fixture intentionally carries no durable catalog/Diet schema.
    # Compose the same narrow request seam in an explicit unavailable mode so
    # absence cannot reactivate the retired legacy profile reads.
    player_profile_reader = PlayerProfileReader.unavailable()
    team_matchup_query_service = None
    if not demo_database:
        athlete_catalog_service = AthleteCatalogService(
            engine,
            settings=settings,
            nba_stats_provider=nba_stats_provider,
            write_fence=write_fence,
        )
        from app.services.athlete_mapping_repository import AthleteMappingRepository
        from app.services.athlete_resolver import AthleteResolver
        from app.services.event_catalog_service import EventCatalogService
        from app.services.event_mapping_repository import EventMappingRepository
        from app.services.event_resolver import EventResolver

        athlete_mapping_repository = AthleteMappingRepository(engine)
        athlete_resolver = AthleteResolver(
            athlete_catalog_service,
            mapping_repository=athlete_mapping_repository,
        )
        event_catalog_service = EventCatalogService(
            engine,
            settings=settings,
            nba_stats_provider=nba_stats_provider,
            write_fence=write_fence,
        )
        # The repository rechecks a governed decision inside its own
        # transaction, so it is composed with the same configured match window
        # the resolver applies outside it.
        event_mapping_repository = EventMappingRepository(engine, settings=settings)
        event_resolver = EventResolver(
            event_catalog_service,
            mapping_repository=event_mapping_repository,
            settings=settings,
        )
        player_diet_service = PlayerDietService(
            engine,
            athlete_catalog=athlete_catalog_service,
            nba_stats_provider=nba_stats_provider,
            pbp_stats_provider=pbp_stats_provider,
            write_fence=write_fence,
            publication_reader=publication_reader,
            baseline_settings=settings.player_diet_baseline,
        )
        player_profile_reader = PlayerProfileReader(
            AthleteCatalogReader(engine), player_diet_service.repository
        )
        team_matchup_repository = TeamMatchupRepository(
            engine,
            write_fence=write_fence,
            publication_write_capability=publication_write_capability,
        )
        team_matchup_query_service = TeamMatchupQueryService(
            team_matchup_repository,
            publication_reader=publication_reader,
            l15_expectation_resolver=l15_expectation_resolver,
        )
        from app.services.canonical_game_ledger import (
            CanonicalGameLedgerRepository,
            LedgerSchemaUnavailable,
            record_schema_drift,
        )
        from app.services.ledger_backfill import (
            AcceptedObservationParticipantCatalog,
            CollectionObservationLedgerRecorder,
            LedgerBackfillService,
            collection_control_reconciliation_sink,
        )
        from app.services.ledger_matchup_materialization import (
            LedgerMatchupMaterializationService,
        )
        from app.services.ledger_materialization import (
            LedgerCorrectionQueue,
            LedgerMaterializationService,
        )
        from app.services.ledger_parity import (
            LedgerParityArtifactRepository,
            LegacyParityDiagnosticReader,
        )

        try:
            canonical_game_ledger_repository = CanonicalGameLedgerRepository(
                engine,
                correction_sink=LedgerCorrectionQueue(require_governance=True),
                schema_drift_sink=record_schema_drift,
            )
        except LedgerSchemaUnavailable:
            # Narrow route tests intentionally bind the app to minimal fixture
            # databases while disabling schema creation.  Ledger workers are
            # not part of those request seams; production/staging must still
            # fail startup when migration 032 has not been applied.
            if settings.environment != "testing":
                raise
        else:
            ledger_materialization_service = LedgerMaterializationService(
                canonical_game_ledger_repository,
                parity_repository=LedgerParityArtifactRepository(engine),
                parity_reader=LegacyParityDiagnosticReader(engine),
                publication_service=publication_service,
            )
            ledger_matchup_materialization_service = LedgerMatchupMaterializationService(
                canonical_game_ledger_repository,
                team_matchup_repository,
                publication_reader=publication_reader,
                l15_expectation_resolver=l15_expectation_resolver,
            )
            ledger_observation_recorder = CollectionObservationLedgerRecorder(engine)
            ledger_backfill_service = LedgerBackfillService(
                provider=pbp_game_logs_provider,
                live_data_provider=nba_live_data_provider,
                athlete_catalog=athlete_catalog_service,
                participant_catalog=AcceptedObservationParticipantCatalog(
                    engine, ledger_observation_recorder
                ),
                observation_recorder=ledger_observation_recorder,
                box_score_provider=NBATrackingProvider(pace_seconds=0.6),
                open_box_score_differences=lambda season: len(
                    collection_control.open_box_score_differences(season=season)
                ),
                reconciliation_sink=collection_control_reconciliation_sink(
                    collection_control, default_season=settings.nba.current_season
                ),
                repository=canonical_game_ledger_repository,
                max_concurrency=1,
            )

    from app.domain.freshness import time_window_timedelta

    # Constructed here rather than beside the matchup services because the
    # player profile read path now reads its Archetype rows from the same
    # governed publication.
    player_game_log_repository = PlayerGameLogRepository(
        engine,
        statistic_catalog=statistic_catalog,
        stats_surface_season=settings.nba.current_season,
        stats_surface_max_age=time_window_timedelta(
            settings.catalog.player_game_log_max_age_hours,
            unit_seconds=3600,
            field="PLAYER_GAME_LOG_MAX_AGE_HOURS",
        ),
        write_fence=write_fence,
        serve_stale=not demo_database,
        publication_reader=publication_reader,
    )
    player_service = PlayerService(
        engine,
        settings=settings,
        publication_reader=research_publications,
        profile_reader=player_profile_reader,
        game_logs=player_game_log_repository,
    )
    data_refresh_jobs_service = build_data_refresh_job_service(
        engine,
        settings,
        data_service=data_service,
        player_service=player_service,
    )

    board_collaborators = {
        "provider_registry": cached_dfs_providers,
        "settings": settings,
        "statistic_catalog": statistic_catalog,
        "athlete_resolver": athlete_resolver,
        "athlete_mapping_repository": athlete_mapping_repository,
        "event_resolver": event_resolver,
        "event_mapping_repository": event_mapping_repository,
    }
    dfs_board_service = DFSBoardService(
        max_concurrency=3,
        deadline_seconds=settings.providers.dfs_board_deadline_seconds,
        **board_collaborators,
    )
    comparison_board_service = ComparisonBoardService(
        dfs_board_service,
        athlete_catalog=athlete_catalog_service,
        event_catalog=event_catalog_service,
        settings=settings,
    )
    # The published board is assembled from the comparison board alone; it owns
    # no client of its own, so composing it here creates no new connection.
    dfs_board_response_service = DFSBoardResponseService(
        comparison_board_service,
        settings=settings,
    )
    matchup_injury_service = MatchupInjuryService(
        provider=injury_provider,
        snapshot_repository=injury_snapshot_repository,
        # The engine-bound reader takes the request's connection, so a report
        # reconciled on a Matchup's read reads the catalog from its snapshot.
        athlete_catalog=(AthleteCatalogReader(engine) if athlete_catalog_service is not None else None),
        enabled=settings.features.injury_report_enabled,
    )
    projection_archive = (
        None
        if demo_database
        else ProjectionArchive(
            engine,
            statistic_catalog,
            max_markets=settings.providers.projection_archive_max_markets,
        )
    )
    if projection_archive is not None:
        if athlete_mapping_repository is not None:
            athlete_mapping_repository.set_projection_replay(projection_archive.replay_athlete_decision)
        if event_mapping_repository is not None:
            event_mapping_repository.set_projection_replay(projection_archive.replay_event_decision)
    projection_query = NBAMarketQuery(season=settings.nba.current_season)
    projection_read_scopes = tuple(
        ProjectionArchiveReadScope(
            provider=provider,
            query=projection_query,
        )
        for provider in dfs_provider_names()
    )
    projection_read_scopes_by_provider = {scope.provider: scope for scope in projection_read_scopes}
    projection_record_scopes = tuple(
        projection_read_scopes_by_provider[provider] for provider in settings.providers.dfs_enabled_providers
    )
    projection_record_default_scope = projection_read_scopes_by_provider[
        settings.features.projection_archive_read_provider
    ]
    projection_recorder = (
        None
        if projection_archive is None
        else ProjectionRecordingService(
            projection_archive,
            projection_record_scopes,
            default_scope=projection_record_default_scope,
        )
    )
    projection_player_pool_reader = (
        LatestProjectionPlayerPoolReader(
            engine,
            projection_read_scopes,
            required_providers=settings.providers.dfs_enabled_providers,
            provider_live_max_age=dfs_provider_live_max_ages(),
            event_reader=event_catalog_service,
        )
        if settings.features.projection_archive_read_enabled
        else None
    )
    projection_collection_coordinator = None
    if projection_recorder is not None:
        from app.services.projection_collection import ProjectionCollectionCoordinator

        projection_collection_coordinator = ProjectionCollectionCoordinator(
            engine,
            # The collector answers no request, so it is not held to the
            # request-time ceiling.
            board_service=DFSBoardService(
                max_concurrency=dfs_provider_slots,
                deadline_seconds=settings.projection_collection.board_deadline.total_seconds(),
                **board_collaborators,
            ),
            recording_service=projection_recorder,
            event_reader=(event_catalog_service.get_events if event_catalog_service is not None else None),
            season=settings.nba.current_season,
            settings=settings.projection_collection,
            providers=settings.providers.dfs_enabled_providers,
        )
        if collection_operations is not None:
            collection_operations.set_projection_collection(projection_collection_coordinator)
    # The database-only projection reader is the sole Slate/Matchup/Selection
    # source after the #110 cutover.  There is no request-time legacy fallback:
    # when the archive read gate is off the pool is simply absent, never a
    # provider-driven build.
    slate_player_pool = projection_player_pool_reader
    from app.services.injury_listing import StoredInjuryListing
    from app.services.injury_minutes import InjuryMinutesService
    from app.services.injury_refresh import InjuryReportRefreshService

    injury_listing_service = StoredInjuryListing(
        minutes=InjuryMinutesService(
            player_logs=player_game_log_repository,
            settings=settings,
            publication_reader=research_publications,
        ),
        event_catalog=event_catalog_service,
        snapshot_repository=injury_snapshot_repository,
        # Names the Slate's injured players, read for those ids alone.
        athlete_catalog=AthleteCatalogReader(engine) if athlete_catalog_service is not None else None,
        settings=settings,
        enabled=settings.features.injury_report_enabled,
    )
    injury_refresh_service = InjuryReportRefreshService(
        injuries=matchup_injury_service,
        event_catalog=event_catalog_service,
        settings=settings,
    )
    # One snapshot memo serves the Slate's trailing families, Target resolution
    # and the slate edges, so a process captures each generation once and the
    # Slate names the families its games' Matchups read (#422, #552).
    snapshot_reuse = PublicationSnapshotReuse()
    from app.services.game_logs_source import (
        StoredGameLogsSource,
    )

    player_tracking_repository = PlayerTrackingRepository(engine)
    game_logs_source = StoredGameLogsSource(
        player_game_log_repository,
        tracking=player_tracking_repository,
    )
    from app.services.event_catalog_repository import EventCatalogRepository
    from app.services.posted_lines import PostedLinesReader, StoredSchedule
    from app.services.team_filter_rankings import PlayerDietReader

    # The game service stays provider-free: it reads the schedule and the
    # archived pool through stored-only seams, never the catalog service (which
    # owns a provider-backed refresh) or a reader holding it.
    stored_schedule = StoredSchedule(EventCatalogRepository(engine))
    stored_posted_line_pool = (
        LatestProjectionPlayerPoolReader(
            engine,
            projection_read_scopes,
            required_providers=settings.providers.dfs_enabled_providers,
            provider_live_max_age=dfs_provider_live_max_ages(),
            event_reader=stored_schedule,
        )
        if projection_player_pool_reader is not None
        else None
    )
    closing_line_reader = (
        ClosingLineReader(engine) if inspect(engine).has_table(ClosingLine.__tablename__) else None
    )
    athlete_catalog_reader = AthleteCatalogReader(engine) if athlete_catalog_service is not None else None
    from app.services.sportsbook_quotes import SportsbookQuoteReader

    # Wired only when ODDS_API_ENABLED is true, as for the Matchup.
    sportsbook_quote_reader = (
        SportsbookQuoteReader(engine) if settings.odds_api.enabled and not demo_database else None
    )
    game_service = GameService(
        engine,
        redis_client=redis_client,
        settings=settings,
        game_logs_source=game_logs_source,
        # Read-only Diet access over the service's own repository: the full
        # service owns a provider-backed refresh, so injecting it -- or a
        # wrapper around it -- would leave the adapters reachable from here.
        player_diets=(
            PlayerDietReader(player_diet_service.repository) if player_diet_service is not None else None
        ),
        team_matchups=team_matchup_query_service,
        team_filter_rankings=season_rankings,
        publication_reader=research_publications,
        game_log_seasons=player_game_log_repository,
        # Read-only Catalog access bound to the engine directly: the full
        # service owns a provider-backed refresh, so injecting it -- or a
        # wrapper around it -- would leave that adapter reachable from here.
        athlete_catalog=athlete_catalog_reader,
        # The closing-line table exists once migration 067 has run; the
        # read-only demo database never has it.
        closing_lines=closing_line_reader,
        injury_reports=injury_snapshot_repository,
        posted_lines=(
            PostedLinesReader(
                event_catalog=stored_schedule,
                player_pool=stored_posted_line_pool,
                settings=settings,
                closing_lines=closing_line_reader,
                athlete_catalog=athlete_catalog_reader,
                sportsbook_reader=sportsbook_quote_reader,
            )
            if event_catalog_service is not None
            else None
        ),
    )
    from app.services.next_opponent import NextOpponentService

    next_opponent_service = NextOpponentService(game_service, event_catalog_service, season_rankings)
    matchup_player_pool_reader = projection_player_pool_reader
    selection_player_pool_reader = (
        ProjectionSelectionPlayerPoolReader(projection_player_pool_reader)
        if projection_player_pool_reader is not None
        else None
    )
    matchup_selection_service = MatchupSelectionService(
        event_catalog=event_catalog_service,
        player_pool=selection_player_pool_reader,
        player_logs=player_game_log_repository,
        archetypes=PlayerArchetypeRepository(engine),
        statistic_catalog=statistic_catalog,
        settings=settings,
        publication_reader=research_publications,
        engine=engine,
    )
    matchup_service = MatchupService(
        event_catalog=event_catalog_service,
        player_pool=matchup_player_pool_reader,
        player_logs=player_game_log_repository,
        player_diets=player_diet_service,
        team_matchups=team_matchup_query_service,
        stats_freshness=stats_freshness_repository,
        settings=settings,
        statistic_catalog=statistic_catalog,
        injuries=matchup_injury_service,
        database_only=not demo_database,
        publication_reader=research_publications,
        engine=engine,
        # Names an Unscheduled Matchup's players (crf04/statsplus#95) through
        # the same engine-bound reader, so no catalog refresh is reachable.
        athlete_catalog=(AthleteCatalogReader(engine) if athlete_catalog_service is not None else None),
        # Wired only when ODDS_API_ENABLED is true (the web service needs the
        # flag but never the key).  Disabled, the Matchup serves ``{}`` even
        # if quotes were stored earlier.
        sportsbook_reader=sportsbook_quote_reader,
        # The stored team context (crf04/statsplus#466); the read-only demo
        # database has no such tables.
        game_context=None if demo_database else GameContextRepository(engine),
    )
    from app.services.slate_board import SlateBoardService

    # The board reads the Slate's pool, the stored injury report, the
    # Matchup's sportsbook reader and the athlete catalog; it composes no Matchup.
    slate_board_service = SlateBoardService(
        event_catalog=event_catalog_service,
        player_pool=projection_player_pool_reader,
        injuries=matchup_injury_service,
        sportsbook_reader=sportsbook_quote_reader,
        statistic_catalog=statistic_catalog,
        settings=settings,
        athlete_catalog=athlete_catalog_reader,
        engine=engine,
    )
    slate_service = SlateService(
        event_catalog_service,
        settings=settings,
        player_pool=slate_player_pool,
        injuries=matchup_injury_service,
        injury_counts=injury_listing_service,
        injured_players=injury_listing_service,
        posted_players=slate_board_service,
        publication_reader=research_publications,
        matchup_snapshot=lambda reader: capture_matchup_labels(settings, reader, snapshot_reuse),
    )
    user_service = UserService(
        engine,
        settings=settings,
        player_logs=player_game_log_repository,
        publication_reader=research_publications,
    )
    # Target resolution reads no provider: it composes the same Slate and
    # Matchup documents the slate and matchup routes already serve, so the
    # two surfaces cannot disagree about one game.
    # One Matchup cache serves both, so a ticker read and a Targets read on
    # the same process share each composed Matchup (crf04/statsplus-backend#422).
    matchup_cache = ComposedMatchupCache(redis_client)
    target_resolution_service = TargetResolutionService(
        targets=user_service,
        slates=slate_service,
        matchups=matchup_service,
        # One Publication snapshot and a stored-only injury reader for the
        # whole resolve, the same two promises the preview (#253) already
        # makes: without these, a per-game ``get_matchup`` call may open its
        # own snapshot and reach the live injury provider from inside a GET.
        publication_reader=research_publications,
        injuries=StoredMatchupInjuryReader(matchup_injury_service),
        settings=settings,
        snapshot_reuse=snapshot_reuse,
        matchup_cache=matchup_cache,
        # A Position and a season average are read from the engine-bound
        # catalog and the Regular Season logs, never from a provider.
        player_logs=player_game_log_repository,
        athlete_catalog=athlete_catalog_reader,
        engine=engine,
        player_pool=projection_player_pool_reader,
    )
    # The home page's slate edges compose the same two documents under the same
    # promises: one Publication snapshot, stored-only injuries, no provider.
    slate_edges_service = SlateEdgesService(
        slates=slate_service,
        matchups=matchup_service,
        publication_reader=research_publications,
        injuries=StoredMatchupInjuryReader(matchup_injury_service),
        settings=settings,
        redis_client=redis_client,
        snapshot_reuse=snapshot_reuse,
        matchup_cache=matchup_cache,
        engine=engine,
        player_pool=projection_player_pool_reader,
    )
    # The backtest reaches past the Matchup because its question is not about
    # one game: it composes the league-wide game-log rows against the
    # opponent, the Diet those players ate, and their Season rates. Diet
    # access is the same read-only wrapper the game-log path uses, so the
    # provider-backed refresh service stays unreachable from here.
    target_backtest_service = TargetBacktestService(
        targets=user_service,
        player_logs=player_game_log_repository,
        player_diets=(
            PlayerDietReader(player_diet_service.repository) if player_diet_service is not None else None
        ),
        statistic_catalog=statistic_catalog,
        settings=settings,
        publication_reader=research_publications,
        engine=engine,
        redis_client=redis_client,
        athlete_catalog=athlete_catalog_reader,
    )
    # A preview composes the two Target reads from one Publication snapshot
    # and reads injuries stored-only: the Matchup route may refresh them from
    # the provider, but a preview promises no provider call and no write.
    target_preview_service = TargetPreviewService(
        backtests=target_backtest_service,
        resolutions=target_resolution_service,
        matchups=matchup_service,
        injuries=StoredMatchupInjuryReader(matchup_injury_service),
        settings=settings,
        publication_reader=research_publications,
    )

    rotation_repository = RotationRepository(engine)
    on_off_service = OnOffService(
        pbp_stats_provider,
        settings,
        redis_client=redis_client,
        segments=None if demo_database else LineupSegmentRepository(engine),
    )
    return ApplicationDependencies(
        settings=settings,
        engine=engine,
        redis_client=redis_client,
        nba_stats_provider=nba_stats_provider,
        pbp_stats_provider=pbp_stats_provider,
        dfs_providers=dfs_providers,
        dfs_board_service=dfs_board_service,
        game_service=game_service,
        slate_service=slate_service,
        matchup_service=matchup_service,
        matchup_selection_service=matchup_selection_service,
        player_service=player_service,
        team_service=team_service,
        next_opponent_service=next_opponent_service,
        data_service=data_service,
        data_refresh_jobs_service=data_refresh_jobs_service,
        athlete_catalog_service=athlete_catalog_service,
        athlete_mapping_repository=athlete_mapping_repository,
        athlete_resolver=athlete_resolver,
        event_catalog_service=event_catalog_service,
        event_mapping_repository=event_mapping_repository,
        event_resolver=event_resolver,
        provider_health_service=provider_health_service,
        nl_service=NLService(
            engine,
            settings=settings,
            publication_reader=research_publications,
            llm_budget=LLMDailyBudget(build_storage(settings)),
        ),
        user_service=user_service,
        dfs_snapshot_cache=dfs_snapshot_cache,
        statistic_catalog=statistic_catalog,
        comparison_board_service=comparison_board_service,
        dfs_board_response_service=dfs_board_response_service,
        player_diet_service=player_diet_service,
        pbp_game_logs_provider=pbp_game_logs_provider,
        nba_live_data_provider=nba_live_data_provider,
        game_logs_source=game_logs_source,
        slate_edges_service=slate_edges_service,
        injury_listing_service=injury_listing_service,
        injury_refresh_service=injury_refresh_service,
        collector_tokens=collector_tokens,
        collection_control=collection_control,
        observation_ingestion=observation_ingestion,
        publication_service=publication_service,
        collection_operations=collection_operations,
        canonical_game_ledger_repository=canonical_game_ledger_repository,
        ledger_materialization_service=ledger_materialization_service,
        ledger_backfill_service=ledger_backfill_service,
        ledger_matchup_materialization_service=ledger_matchup_materialization_service,
        publication_reader=publication_reader,
        projection_archive=projection_archive,
        projection_recorder=projection_recorder,
        projection_player_pool_reader=projection_player_pool_reader,
        projection_collection_coordinator=projection_collection_coordinator,
        target_resolution_service=target_resolution_service,
        target_backtest_service=target_backtest_service,
        target_preview_service=target_preview_service,
        rotation_repository=rotation_repository,
        rotation_service=RotationService(
            rotation_repository,
            athlete_catalog_service,
            game_service.default_season,
            game_service,
            injury_reports=injury_snapshot_repository,
            lineups=TeamLineupRepository(engine),
        ),
        player_season_stats_service=PlayerSeasonStatsService(PlayerSeasonStatsRepository(engine)),
        rotation_collection_service=RotationCollectionService(
            nba_live_data_provider,
            rotation_repository,
            (event_catalog_service.get_events if event_catalog_service is not None else (lambda season: [])),
        ),
        player_tracking_collection_service=PlayerTrackingCollectionService(
            NBATrackingProvider(),
            player_tracking_repository,
            (event_catalog_service.get_events if event_catalog_service is not None else (lambda season: [])),
        ),
        on_off_service=on_off_service,
        injury_scenario_service=InjuryScenarioService(
            injuries=injury_listing_service,
            on_off=on_off_service,
            games=game_service,
            player_pool=projection_player_pool_reader,
            event_catalog=event_catalog_service,
            settings=settings,
            rotations=rotation_repository,
        ),
        target_season_minutes_service=TargetSeasonMinutesService(
            player_logs=player_game_log_repository,
            settings=settings,
            publication_reader=research_publications,
        ),
        diet_baselines_service=DietBaselinesService(
            player_diets=(player_diet_service.repository if player_diet_service else None),
            settings=settings,
            publication_reader=research_publications,
        ),
        # The tally writes; the public demo fixture is read-only.
        research_activity_service=ResearchActivityService(engine, counting=not demo_database),
        usage_event_service=UsageEventService(engine, recording=not demo_database),
        report_service=ReportService(engine),
        minutes_slate_service=MinutesSlateService(engine),
        watchlist_service=WatchlistService(
            engine,
            athlete_catalog=athlete_catalog_service,
            event_catalog=event_catalog_service,
            injury_sources=injury_snapshot_repository,
            settings=settings,
        ),
        slate_board_service=slate_board_service,
    )


def get_dependencies() -> ApplicationDependencies:
    """Return dependencies belonging to the active Flask application."""

    dependencies = current_app.extensions.get("dependencies")
    if dependencies is None:
        raise RuntimeError("Application dependencies have not been initialized")
    return dependencies


__all__ = ["ApplicationDependencies", "build_dependencies", "get_dependencies"]
