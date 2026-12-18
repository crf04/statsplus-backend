"""Application factory for the NBA stats backend."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from flask import Flask

logger = logging.getLogger(__name__)


def create_app(config_overrides: dict[str, Any] | None = None) -> Flask:
    """Create and configure the Flask application."""
    from dotenv import load_dotenv
    from flask import Flask
    from flask_cors import CORS

    from app.config.settings import RuntimeSettings, load_settings, set_runtime_settings
    from app.utils.json_logging import configure_json_logging
    from app.utils.request_id import HEADER_NAME as REQUEST_ID_HEADER

    load_dotenv()

    config_overrides = config_overrides or {}
    supplied_settings = config_overrides.get("RUNTIME_SETTINGS")
    if isinstance(supplied_settings, RuntimeSettings):
        settings = supplied_settings
    else:
        settings = load_settings(overrides=config_overrides)
    # Only the web app limits statements; the nightly, the collector and
    # migrations build their settings without ever passing through here.
    web_timeout = settings.database.web_statement_timeout_ms
    if (
        web_timeout
        and settings.database.statement_timeout_ms is None
        and settings.database.url.startswith(("postgres://", "postgresql"))
    ):
        settings = settings.model_copy(
            update={"database": settings.database.model_copy(update={"statement_timeout_ms": web_timeout})}
        )
    set_runtime_settings(settings)
    configure_json_logging(settings.log_level)

    app = Flask(__name__)
    # Flask 3 ignores the JSON_SORT_KEYS config key; the provider decides.
    # Keys stay sorted because the frontend renders some columns in key
    # order.  Compact output is explicit because debug mode (FLASK_DEBUG=1,
    # as .env.example sets) would otherwise indent, roughly doubling large
    # bodies such as the Matchup document.
    app.json.sort_keys = True
    app.json.compact = True
    app.config.update(
        # Reject oversized bodies with 413 before a route reads them.
        MAX_CONTENT_LENGTH=1024 * 1024,
        TESTING=settings.environment == "testing",
        FLASK_ENV=settings.environment,
        LOG_LEVEL=settings.log_level,
        PORT=settings.port,
        RUNTIME_SETTINGS=settings,
    )
    app.extensions["runtime_settings"] = settings
    if config_overrides:
        app.config.update(config_overrides)

    CORS(
        app,
        origins=settings.cors.allowed_origins,
        always_send=False,
        expose_headers=[REQUEST_ID_HEADER],
    )

    _register_request_headers(app)
    _initialize_dependencies(app)
    _assemble_dependencies(app)
    _verify_schema_is_current(app)
    _register_error_handlers(app)
    _register_blueprints(app)
    # Before rate limiting: its hook signs the caller in, which can take long
    # enough to cross midnight, and a read counts for the day it arrived.
    _register_research_counting(app)
    _register_usage_recording(app)
    _register_rate_limiting(app)

    return app


def _verify_schema_is_current(app: Flask) -> None:
    """Fail closed on boot when a real deployment schema is behind the code."""

    from app.startup_schema_guard import verify_schema_is_current

    settings = app.extensions["runtime_settings"]
    engine = getattr(app.extensions["dependencies"], "engine", None)
    if engine is None:
        return
    verify_schema_is_current(engine, settings)


def _register_request_headers(app: Flask) -> None:
    """Correlate every request with one safe ID and echo it to callers."""

    import time

    from flask import g, request

    from app.utils.request_id import HEADER_NAME, resolve_request_id

    @app.before_request
    def bind_request_id() -> None:
        g.request_id = resolve_request_id(request.headers.get(HEADER_NAME))
        g.request_started_at = time.perf_counter()

    @app.after_request
    def attach_request_id(response):  # type: ignore[no-untyped-def]
        request_id = getattr(g, "request_id", None)
        if not request_id:
            request_id = resolve_request_id(request.headers.get(HEADER_NAME))
        response.headers.setdefault(HEADER_NAME, request_id)
        started_at = getattr(g, "request_started_at", None)
        if started_at is not None:
            rule = request.url_rule.rule if request.url_rule is not None else request.path
            duration_ms = (time.perf_counter() - started_at) * 1000.0
            # The route stamps ``targets_cache`` on g from the cache state
            # the Target backtest service returned; until it exists every
            # request reports the unbilled '-'.
            logger.info(
                "request method=%s rule=%s status=%s duration_ms=%.2f " "request_id=%s targets_cache=%s",
                request.method,
                rule,
                response.status_code,
                duration_ms,
                request_id,
                getattr(g, "targets_cache", "-"),
            )
        return response


def _assemble_dependencies(app: Flask) -> None:
    """Construct or accept the one dependency graph used by all routes."""

    supplied_dependencies = app.config.get("DEPENDENCIES")
    if supplied_dependencies is not None:
        app.extensions["dependencies"] = supplied_dependencies
        _expose_legacy_service_aliases(app, supplied_dependencies)
        return

    from app.dependencies import build_dependencies

    dependencies = build_dependencies(app.extensions["runtime_settings"])
    app.extensions["dependencies"] = dependencies
    _expose_legacy_service_aliases(app, dependencies)


def _expose_legacy_service_aliases(app: Flask, dependencies: Any) -> None:
    """Expose read-only aliases for older diagnostics without lazy factories.

    Route code resolves ``app.extensions['dependencies']`` exclusively.  The
    alias is retained for existing operational/tests integrations that inspect
    the assembled graph directly.
    """

    app.extensions["request_services"] = {
        name: getattr(dependencies, f"{name}_service")
        for name in (
            "game",
            "player",
            "team",
            "data",
            "nl",
            "user",
            "data_refresh_jobs",
            "provider_health",
        )
        if hasattr(dependencies, f"{name}_service")
    }


def _initialize_dependencies(app: Flask) -> None:
    """Initialize optional runtime dependencies without making imports fail."""
    settings = app.extensions["runtime_settings"]
    if settings.environment != "production" and not app.config.get("SKIP_TABLE_CREATE", False):
        try:
            from app.models import create_all_tables

            create_all_tables()
        except Exception as error:
            logger.warning("Could not create database tables: %s", error)

    if not app.config.get("SKIP_FIREBASE_INIT", False):
        try:
            from app.utils.firebase_admin import initialize_firebase_admin

            initialize_firebase_admin(app.extensions["runtime_settings"])
        except Exception as error:
            logger.warning("Firebase Admin initialization skipped: %s", error)


def _register_blueprints(app: Flask) -> None:
    """Register the public API blueprints in one place."""
    from app.routes.admin_routes import admin_bp
    from app.routes.collection_routes import collection_bp
    from app.routes.data_update_routes import data_bp
    from app.routes.dfs_routes import dfs_bp
    from app.routes.diet_routes import diet_bp
    from app.routes.game_routes import (
        game_bp,
        injuries_bp,
        injury_scenarios_bp,
        matchups_bp,
    )
    from app.routes.health_routes import health_bp, liveness_bp
    from app.routes.minutes_routes import minutes_bp
    from app.routes.nl_routes import nl_bp
    from app.routes.on_off_routes import on_off_bp
    from app.routes.player_routes import player_bp
    from app.routes.report_routes import report_bp, research_bp
    from app.routes.team_routes import team_bp
    from app.routes.usage_routes import usage_bp
    from app.routes.user_routes import user_bp
    from app.routes.watchlist_routes import watchlist_bp

    app.register_blueprint(player_bp, url_prefix="/api/players")
    app.register_blueprint(game_bp, url_prefix="/api/games")
    app.register_blueprint(matchups_bp, url_prefix="/api/matchups")
    app.register_blueprint(injuries_bp, url_prefix="/api/injuries")
    app.register_blueprint(injury_scenarios_bp, url_prefix="/api/injury_scenarios")
    app.register_blueprint(team_bp, url_prefix="/api/teams")
    app.register_blueprint(data_bp, url_prefix="/api/data")
    app.register_blueprint(dfs_bp, url_prefix="/api/dfs")
    app.register_blueprint(nl_bp, url_prefix="/api")
    app.register_blueprint(on_off_bp, url_prefix="/api")
    app.register_blueprint(health_bp)
    app.register_blueprint(liveness_bp)
    app.register_blueprint(diet_bp, url_prefix="/api/diet")
    app.register_blueprint(user_bp, url_prefix="/api/user")
    app.register_blueprint(collection_bp, url_prefix="/api")
    app.register_blueprint(admin_bp, url_prefix="/api/admin")
    app.register_blueprint(usage_bp, url_prefix="/api/usage")
    app.register_blueprint(report_bp, url_prefix="/api/reports")
    app.register_blueprint(research_bp, url_prefix="/api/research")
    app.register_blueprint(minutes_bp, url_prefix="/api/minutes")
    app.register_blueprint(watchlist_bp, url_prefix="/api/user")


def _register_rate_limiting(app: Flask) -> None:
    """Enforce the per-user and per-IP request limits."""

    from app.utils.rate_limit import init_rate_limiting

    init_rate_limiting(app, app.extensions["runtime_settings"])


def _register_research_counting(app: Flask) -> None:
    """Tally each qualifying research read for the signed-in account (#213).

    Two hooks bracket the route.  Before it, a read on a counted route notes the
    Eastern date it *arrived* on, so a long read that finishes after midnight
    still counts for the day it started.  After it, only a successful (2xx) read
    by a verified account is counted: anonymous and local-bypass requests are
    not researchers, and a route that answered 2xx without loading anything
    clears ``g.research_action`` (the batch Backtest does when no Target's
    Backtest was served).  The write is deferred to ``response.call_on_close``,
    which the WSGI server runs once the response has been sent, so counting adds
    nothing to the reader's wait.  Nothing here may fail a read: both hooks are
    guarded, and the deferred write swallows its own errors.
    """

    from functools import partial

    from flask import g, request

    from app.services.research_activity import RESEARCH_ENDPOINTS
    from app.utils.auth import get_current_user

    def counting_service():  # type: ignore[no-untyped-def]
        service = getattr(app.extensions["dependencies"], "research_activity_service", None)
        return service if service is not None and service.counting else None

    @app.before_request
    def note_research_read_day() -> None:
        try:
            if (request.method, request.endpoint) not in RESEARCH_ENDPOINTS:
                return
            service = counting_service()
            if service is not None:
                g.research_game_day = service.today()
        except Exception:
            logger.warning("Could not schedule a research action count", exc_info=True)

    @app.after_request
    def count_research_read(response):  # type: ignore[no-untyped-def]
        try:
            game_day = g.get("research_game_day")
            if game_day is None or not g.get("research_action", True):
                return response
            if not 200 <= response.status_code < 300:
                return response
            user = get_current_user()
            if not user or not user.get("uid") or user.get("is_dev_bypass"):
                return response
            service = counting_service()
            if service is not None:
                response.call_on_close(partial(service.record_quietly, user["uid"], game_day))
        except Exception:
            logger.warning("Could not schedule a research action count", exc_info=True)
        return response


def _register_usage_recording(app: Flask) -> None:
    """Record each web action on its endpoint's successful response (#261).

    Only a 2xx answer to a ``web``-source request from a verified account
    records: a request carrying the connector's header is the MCP server acting
    for the user, and the local bypass user is not a person.  The write is
    queued on the service's background writer, which never blocks, so it adds
    nothing to the reader's wait or to the next request on its connection.  Nothing here may fail a
    read.
    """

    from flask import g, request

    from app.models.usage_event import SOURCE_WEB
    from app.services.usage_events import WEB_ACTION_ENDPOINTS, request_source
    from app.utils.auth import get_current_user

    @app.before_request
    def note_request_instant() -> None:
        # The instant the request arrived, so a route that runs past Eastern
        # midnight still records the day it started.
        try:
            service = getattr(app.extensions["dependencies"], "usage_event_service", None)
            if service is not None and (request.method, request.endpoint) in WEB_ACTION_ENDPOINTS:
                g.usage_request_at = service.now()
        except Exception:
            logger.warning("Could not note a usage request instant", exc_info=True)

    @app.after_request
    def record_web_action(response):  # type: ignore[no-untyped-def]
        try:
            # A route that names its action itself (a Report Builder publish)
            # names web use whichever client posted it, the MCP server included.
            name = g.get("usage_web_action")
            if name is None:
                name = WEB_ACTION_ENDPOINTS.get((request.method, request.endpoint))
                if name is None or request_source() != SOURCE_WEB:
                    return response
            if not 200 <= response.status_code < 300:
                return response
            user = get_current_user()
            if not user or not user.get("uid") or user.get("is_dev_bypass"):
                return response
            service = getattr(app.extensions["dependencies"], "usage_event_service", None)
            if service is not None:
                service.submit_daily(
                    user["uid"], SOURCE_WEB, name, g.get("usage_request_at") or service.now()
                )
        except Exception:
            logger.warning("Could not schedule a usage event", exc_info=True)
        return response

    # Registered last, so it runs first and its write precedes the action's.
    @app.after_request
    def record_active(response):  # type: ignore[no-untyped-def]
        try:
            pending = g.get("usage_active")
            service = getattr(app.extensions["dependencies"], "usage_event_service", None)
            if pending is not None and service is not None:
                uid, source, at = pending
                service.submit_daily(uid, source, "active", at)
        except Exception:
            logger.warning("Could not schedule a usage event", exc_info=True)
        return response


def _register_error_handlers(app: Flask) -> None:
    """Register consistent JSON error responses."""
    from app.errors import register_error_handlers

    register_error_handlers(app)
