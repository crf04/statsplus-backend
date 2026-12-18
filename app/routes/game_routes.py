"""Slate, ladder and game-log HTTP adapters.

The slate, slate-edges and ladder reads (crf04/statsplus#211) and the
game-log, Slate and Matchup preview images (crf04/statsplus#285, #320) are
anonymous:
they carry no auth decorator, so an ``Authorization`` header is ignored and
the rate limiter counts the caller by IP. The game-log read (crf04/statsplus#381)
answers anyone too, but attaches a valid token, waitlisted included, so a
signed-in caller keeps the uid bucket and only an admitted one sees prices.
Every other route here requires authentication.

The slate route delegates one optional ET date to the persisted-schedule
service. The game-log route parses query parameters into one typed
:class:`GameLogQuery` and calls :meth:`GameService.get_filtered_logs`: Flask
serves requests with worker threads, so no event loop is created per request
(#10).  Malformed filters raise a 400 ``invalid_input`` response; provider
timeouts keep the documented 503 ``provider_unavailable`` contract.
"""

import logging
import re
import threading
from datetime import UTC, date, datetime
from typing import Any

import requests
from flask import Blueprint, Response, current_app, g, jsonify, request
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.datastructures import MultiDict

from ..config.settings import current_nba_season
from ..dependencies import get_dependencies
from ..domain.nba_teams import NBA_TEAM_TRICODES
from ..domain.slate_time import slate_date_for_instant
from ..errors import (
    InvalidInputError,
    ProviderUnavailableError,
    ResourceNotFoundError,
    SelectedSeasonUnavailableError,
    redact_public_value,
    sanitize_public_value,
)
from ..models.game_logs import GameLogFilterError, GameLogQuery
from ..services.database_first_activation import ReadSeason, SeasonUnavailable
from ..services.game_log_preview import GameLogPreviewService, parse_line, parse_line_type
from ..services.matchup_slate_preview import MatchupSlatePreviewService
from ..services.nba_stats_adapter import validate_canonical_season
from ..services.posted_lines import without_prices
from ..services.research_season import season_is_pinned, season_scoped
from ..services.serving_season import next_season
from ..services.slate_board import BOARD_SOURCES
from ..utils.auth import get_current_user, is_waitlisted, require_auth, require_auth_optional_allow_waitlisted
from ._selected_season import season_argument, season_refusals, selected
from ._service_proxy import CurrentAppService

logger = logging.getLogger(__name__)

# Initialize blueprint and services
game_bp = Blueprint("games", __name__)
#: Matchups with no Slate game (crf04/statsplus#95), served at
#: ``/api/matchups``; they share this module's Matchup parameter rules.
matchups_bp = Blueprint("matchups", __name__)
#: The stored official injury report (crf04/statsplus#220), served at
#: ``/api/injuries``.
injuries_bp = Blueprint("injuries", __name__)
#: Injury Scenarios built from the report, game logs and on/off splits
#: (crf04/statsplus#220), served at ``/api/injury_scenarios``.
injury_scenarios_bp = Blueprint("injury_scenarios", __name__)


game_service = CurrentAppService("game")
slate_service = CurrentAppService("slate")
slate_edges_service = CurrentAppService("slate_edges")
matchup_service = CurrentAppService("matchup")
matchup_selection_service = CurrentAppService("matchup_selection")
injuries_service = CurrentAppService("injury_listing")
rotation_service = CurrentAppService("rotation")
injury_scenarios_service = CurrentAppService("injury_scenario")
slate_board_service = CurrentAppService("slate_board")

_MATCHUP_PARAMETERS = frozenset({"game_id"})
#: The optional Evidence season on Matchup and selection (crf04/statsplus#330).
_SEASON_PARAMETER = frozenset({"season"})
_SELECTION_PARAMETERS = frozenset({"game_id", "player_id"})
_CANONICAL_PLAYER_ID = re.compile(r"[1-9][0-9]*\Z")
_MAX_CANONICAL_PLAYER_ID = (1 << 63) - 1
_UNSCHEDULED_SELECTORS = ("player_id", "player_name", "team")
_UNSCHEDULED_PARAMETERS = frozenset({*_UNSCHEDULED_SELECTORS, "player_team", "opponent"})
_TRICODE = re.compile(r"[A-Za-z]{3}\Z")
_ROTATION_SELECTORS = ("player_name", "team", "game_id")
_ROTATION_PARAMETERS = frozenset(
    {*_ROTATION_SELECTORS, "player_team", "last_n", "season", "with", "without", "game_logs", "date"}
)
_ROTATION_NAME_LISTS = ("with", "without")
_ROTATION_DEFAULT_LAST_N = 5
_ROTATION_MAX_LAST_N = 82
#: Digits no longer than the cap, so a huge value is refused before ``int``.
_LAST_N = re.compile(rf"[0-9]{{1,{len(str(_ROTATION_MAX_LAST_N))}}}\Z")
_NBA_GAME_ID = re.compile(r"[0-9]{10}\Z")
_BOARD_PARAMETERS = frozenset({"date", "season", "market", "game", "team", "sources", "moves"})
#: One player's stored statuses over a date range (crf04/statsplus#494).
_INJURY_HISTORY_PARAMETERS = frozenset({"player", "from_date", "to_date"})


def _is_canonical_player_id(value: str) -> bool:
    return (
        _CANONICAL_PLAYER_ID.fullmatch(value) is not None
        and len(value) <= 19
        and int(value) <= _MAX_CANONICAL_PLAYER_ID
    )


@game_bp.route("/slate", methods=["GET"])
def get_slate():
    """Return the persisted current-season slate for one ET calendar date."""
    service = selected(slate_service, "slate", season_argument())
    with season_refusals():
        return jsonify(
            service.get_slate(
                request.args.get("date"), fallback=request.args.get("fallback"), team_columns=True
            )
        )


@game_bp.route("/slate/edges", methods=["GET"])
def get_slate_edges():
    """Return each slate game's biggest points effects and the slate's picks."""
    service = selected(slate_edges_service, "slate_edges", season_argument())
    with season_refusals():
        return jsonify(service.get_edges(request.args.get("date"), fallback=request.args.get("fallback")))


@injuries_bp.route("", methods=["GET"], strict_slashes=False)
@require_auth
def get_injuries():
    """List the stored official injury report for one ET date, or one team; or one player's statuses over a range."""
    unknown = sorted(set(request.args) - {"date", "team", *_INJURY_HISTORY_PARAMETERS})
    if unknown:
        raise InvalidInputError(
            "The injuries parameters are invalid.",
            public_details={"parameters": [sanitize_public_value(name) for name in unknown]},
        )
    if "player" in request.args:
        conflicting = sorted({"date", "team"} & set(request.args))
        if conflicting:
            raise InvalidInputError(
                "The injuries player cannot be combined with date or team.",
                public_details={"parameters": conflicting},
            )
        return jsonify(
            injuries_service.player_history(
                request.args["player"], request.args.get("from_date"), request.args.get("to_date")
            )
        )
    misplaced = sorted(_INJURY_HISTORY_PARAMETERS & set(request.args))
    if misplaced:
        raise InvalidInputError(
            "The injuries from_date and to_date need a player.",
            public_details={"parameters": misplaced},
        )
    return jsonify(injuries_service.list_injuries(request.args.get("date"), request.args.get("team")))


@injury_scenarios_bp.route("", methods=["GET"], strict_slashes=False)
@require_auth
def get_injury_scenarios():
    """Scenarios for each Questionable, Doubtful or Out player of one ET date."""
    unknown = sorted(set(request.args) - {"date", "game_id", "player", "teammate"})
    if unknown:
        raise InvalidInputError(
            "The injury scenarios parameters are invalid.",
            public_details={"parameters": [sanitize_public_value(name) for name in unknown]},
        )
    user = get_current_user() or {}
    return jsonify(
        injury_scenarios_service.scenarios(
            request.args.get("date"),
            game_id=request.args.get("game_id"),
            player=request.args.get("player"),
            teammate=request.args.get("teammate"),
            user_id=user.get("uid"),
        )
    )


def _invalid_board(*parameters: str) -> InvalidInputError:
    return InvalidInputError(
        f"The board parameters are invalid: {', '.join(parameters)}.",
        public_details={"parameters": list(parameters)},
    )


@game_bp.route("/board", methods=["GET"])
@require_auth
def get_board():
    """Every posted line for one market across one ET date, or the date's market index."""

    unknown = sorted(set(request.args) - _BOARD_PARAMETERS)
    if unknown:
        raise _invalid_board(*(sanitize_public_value(name) for name in unknown))
    for name in _BOARD_PARAMETERS - {"sources"}:
        if len(request.args.getlist(name)) > 1:
            raise _invalid_board(name)
    try:
        slate_date = date.fromisoformat(request.args.get("date", ""))
    except ValueError:
        raise _invalid_board("date") from None
    if slate_date.isoformat() != request.args["date"]:
        raise _invalid_board("date")
    game_id = request.args.get("game")
    if game_id is not None and _NBA_GAME_ID.fullmatch(game_id) is None:
        raise _invalid_board("game")
    team = request.args.get("team")
    if team is not None:
        team = team.upper()
        if team not in NBA_TEAM_TRICODES:
            raise _invalid_board("team")
    sources = None
    if "sources" in request.args:
        sources = frozenset(
            name.strip().casefold() for value in request.args.getlist("sources") for name in value.split(",")
        )
        if not sources or not sources <= BOARD_SOURCES:
            raise _invalid_board("sources")
    moves = request.args.get("moves", "false")
    if moves not in ("true", "false"):
        raise _invalid_board("moves")
    return jsonify(
        slate_board_service.get_board(
            slate_date=slate_date,
            season=season_argument(),
            market=request.args.get("market"),
            game_id=game_id,
            team=team,
            sources=sources,
            moves=moves == "true",
        )
    )


@game_bp.route("/matchup", methods=["GET"])
@require_auth
def get_matchup():
    """Return one stored matchup document for a canonical NBA game."""
    game_ids = request.args.getlist("game_id")
    if (
        set(request.args) - _SEASON_PARAMETER != _MATCHUP_PARAMETERS
        or len(game_ids) != 1
        or not game_ids[0]
        or game_ids[0] != game_ids[0].strip()
    ):
        raise InvalidInputError("The matchup parameters are invalid.")
    service = selected(matchup_service, "matchup", season_argument())
    with season_refusals():
        return jsonify(service.get_matchup(game_id=game_ids[0]))


@game_bp.route("/matchup/selection", methods=["GET"])
@require_auth
def get_matchup_selection():
    """Return the stored-log tables for one canonical matchup selection."""
    if set(request.args) - _SEASON_PARAMETER != _SELECTION_PARAMETERS:
        raise InvalidInputError("The matchup selection parameters are invalid.")
    game_ids = request.args.getlist("game_id")
    player_ids = request.args.getlist("player_id")
    if (
        len(game_ids) != 1
        or not game_ids[0]
        or game_ids[0] != game_ids[0].strip()
        or len(player_ids) != 1
        or not _is_canonical_player_id(player_ids[0])
    ):
        raise InvalidInputError("The matchup selection parameters are invalid.")
    service = selected(matchup_selection_service, "matchup_selection", season_argument())
    with season_refusals():
        return jsonify(service.get_selection(game_id=game_ids[0], player_id=int(player_ids[0])))


def _invalid_unscheduled(*parameters: str) -> InvalidInputError:
    names = ", ".join(parameters)
    return InvalidInputError(
        f"The unscheduled matchup parameters are invalid: {names}.",
        public_details={"parameters": list(parameters)},
    )


@matchups_bp.route("/unscheduled", methods=["GET"])
@require_auth
def get_unscheduled_matchup():
    """Score a player, or a team's players, against one opponent, no game."""
    unknown = sorted(set(request.args) - _UNSCHEDULED_PARAMETERS - _SEASON_PARAMETER)
    if unknown:
        # Only names from the documented vocabulary are echoed back.
        raise _invalid_unscheduled(*(sanitize_public_value(name) for name in unknown))
    selectors = [name for name in _UNSCHEDULED_SELECTORS if name in request.args]
    if len(selectors) != 1:
        raise _invalid_unscheduled(*(selectors or _UNSCHEDULED_SELECTORS))
    (selector,) = selectors
    if "player_team" in request.args and selector != "player_name":
        # player_team only narrows a name; an id or a team needs no narrowing.
        raise _invalid_unscheduled("player_team")
    values = {
        name: request.args.getlist(name)
        for name in (selector, "opponent", "player_team")
        if name in request.args or name != "player_team"
    }
    for name, submitted in values.items():
        if len(submitted) != 1:
            raise _invalid_unscheduled(name)
    value = values[selector][0]
    opponent = values["opponent"][0]
    if _TRICODE.fullmatch(opponent) is None:
        raise _invalid_unscheduled("opponent")
    opponent = opponent.upper()
    scored: dict[str, Any] = {
        "player_id": None,
        "player_name": None,
        "player_team": None,
        "team": None,
    }
    if selector == "player_id":
        if not _is_canonical_player_id(value):
            raise _invalid_unscheduled("player_id")
        scored["player_id"] = int(value)
    elif selector == "player_name":
        if not value.strip():
            raise _invalid_unscheduled("player_name")
        scored["player_name"] = value
        if "player_team" in values:
            player_team = values["player_team"][0]
            if _TRICODE.fullmatch(player_team) is None:
                raise _invalid_unscheduled("player_team")
            scored["player_team"] = player_team.upper()
    else:
        if _TRICODE.fullmatch(value) is None:
            raise _invalid_unscheduled("team")
        scored["team"] = value.upper()
        if scored["team"] == opponent:
            raise _invalid_unscheduled("opponent")
    service = selected(matchup_service, "matchup", season_argument())
    with season_refusals():
        return jsonify(service.get_unscheduled_matchup(opponent=opponent, **scored))


def _default_season() -> str:
    """The season used when a request omits ``season_filter``."""
    return game_service.default_season()


def _parse_game_log_filters() -> tuple[str, GameLogQuery]:
    """Parse the request's query parameters into one :class:`GameLogQuery`."""

    return _game_log_query_from(request.args)


def _game_log_query_from(args: Any) -> tuple[str, GameLogQuery]:
    """Parse game-log parameters (a ``MultiDict``) into a typed query."""

    player_name = args.get("player_name")
    if not player_name:
        raise InvalidInputError("player_name is required.")

    # Only an omitted season discovers the published default.
    season_filter = args.get("season_filter")
    filters = {
        "season_filter": (_default_season() if season_filter is None else season_filter),
        "minutes_filter": args.get("minutes_filter", "0,48"),
        "players_on": args.getlist("players_on[]"),
        "players_off": args.getlist("players_off[]"),
        "date_filter": args.get("date_filter"),
        "date_to": args.get("date_to"),
        "line_date": args.get("line_date"),
        "teams_against": args.getlist("teams_against[]"),
        "rank_filter": args.getlist("rank_filter[]"),
        "opponent_tricode": args.get("opponent_tricode"),
        "location_filter": args.get("location_filter", "Both"),
        "game_filter": args.get("game_filter"),
        "playstyle_range": [
            args.get("playstyle_RTG_min", "0"),
            args.get("playstyle_RTG_max", "200"),
        ],
        # Keep repeated ``self_filters[STAT]`` parameters as ordered pairs;
        # collapsing them into a dict would silently drop same-stat bounds.
        "self_filters": [
            (key[len("self_filters[") : -1], value)
            for key, value in args.items(multi=True)
            if key.startswith("self_filters[") and key.endswith("]")
        ],
    }

    try:
        return player_name, GameLogQuery(**filters)
    except ValidationError as error:
        raise InvalidInputError(
            "One or more game log filters are invalid.",
            detail=error,
            public_details=_game_log_validation_details(error, filters, args),
        ) from error


#: Scalar parameters whose grammar is pydantic's own, which normalizes the
#: value before any check sees it. The name decides two things at the HTTP
#: seam, both publishing the original submitted string rather than the
#: normalized one:
#:
#: - a pydantic-native rejection of one of them, which no typed cause owns,
#:   is translated into facts naming the parameter and that string; and
#: - a typed ``GameLogFilterError`` naming one of them (``date_to`` earlier
#:   than ``date_filter``) reports that string instead of the model's
#:   normalized value.
#:
#: Acceptance is untouched either way.
_PYDANTIC_SCALAR_PARAMETER_NAMES = frozenset(
    {"date_filter", "date_to", "line_date", "location_filter", "game_filter"}
)


def _playstyle_range_failures(
    filters: dict[str, Any],
    args: Any,
) -> list[dict[str, str]]:
    """Facts for an inverted playstyle range, per submitted bound.

    The range spans two query parameters. Only the ones the caller actually
    submitted are named with the bound as it arrived, so a default the
    caller never sent is never blamed for a rejection.
    """

    low, high = filters["playstyle_range"]
    bounds = (
        ("playstyle_RTG_min", low),
        ("playstyle_RTG_max", high),
    )
    return [
        {
            "parameter": parameter,
            # The filters hold exactly the queried bound (the omitted one
            # replaced by its documented default), as submitted strings.
            "values": [sanitize_public_value(str(bound))],
        }
        for parameter, bound in bounds
        if args.getlist(parameter)
    ]


def _redacted_split_values(
    fragments: list[str],
    complete_values: list[str],
) -> list[str]:
    """Publish fragments that keep the sanitization context of the whole value.

    Validators report the bounds or parts of one submitted value
    individually, and splitting on ``,`` can break the context a credential
    pattern needs to match (a quoted value spanning the split). When a
    fragment came from a complete value the sanitizer redacts, the
    sanitized complete value is published instead; ordinary invalid
    fragments -- including long ones the sanitizer only truncates -- are
    untouched, because redaction and length bounding are compared apart.
    """

    published = []
    for fragment in fragments:
        complete = next(
            (
                candidate
                for candidate in complete_values
                if fragment in candidate and redact_public_value(candidate) != candidate
            ),
            None,
        )
        published.append(
            sanitize_public_value(complete) if complete is not None else sanitize_public_value(fragment)
        )
    return list(dict.fromkeys(published))


def _game_log_rejected_filter(
    cause: GameLogFilterError | None,
    validation_error: dict[str, Any],
    filters: dict[str, Any],
    args: Any,
) -> dict[str, Any] | list[dict[str, Any]] | None:
    """One rejected filter as published facts, or none if not safely known."""

    if isinstance(cause, GameLogFilterError):
        if cause.parameter == "playstyle_RTG_range":
            # Internal two-parameter marker, never published as a name:
            # report the bounds the caller actually submitted.
            return _playstyle_range_failures(filters, args)
        submitted = (
            filters.get(cause.parameter) if cause.parameter in _PYDANTIC_SCALAR_PARAMETER_NAMES else None
        )
        if isinstance(submitted, str):
            # A pydantic-parsed scalar (``date_to`` earlier than
            # ``date_filter``) reaches the model normalized: an epoch or
            # other lax spelling would be reported as a date the caller
            # never sent, so publish the value exactly as submitted.
            values = [sanitize_public_value(submitted)]
        else:
            values = _redacted_split_values(
                list(cause.values),
                [cause.context] if isinstance(cause.context, str) else [],
            )
        facts = {
            # Caller-supplied content can appear inside a parameter name
            # (a self_filter's stat), so it is redacted like the values.
            "parameter": sanitize_public_value(cause.parameter),
            "values": values,
        }
        if cause.supported_values is not None:
            facts["supported_values"] = list(cause.supported_values)
        if cause.supported_aliases is not None:
            facts["supported_aliases"] = list(cause.supported_aliases)
        return facts

    # A parser pydantic owns (``date_filter``, ``date_to``,
    # ``location_filter``) has no
    # typed cause, but the route holds exactly the value the caller
    # submitted and it is a scalar string, so publish that. Anything still
    # unknown is skipped, keeping the other rejected filters' facts.
    field = validation_error.get("loc", ())
    field = field[0] if field and isinstance(field[0], str) else None
    submitted = filters.get(field) if field in _PYDANTIC_SCALAR_PARAMETER_NAMES else None
    if isinstance(submitted, str):
        return {
            "parameter": field,
            "values": [sanitize_public_value(submitted)],
        }
    return None


def _game_log_validation_details(
    error: ValidationError,
    filters: dict[str, Any],
    args: Any,
) -> dict[str, Any] | None:
    """The failed game-log parameters a caller can act on, or none.

    Each rejection is translated separately: typed
    :class:`GameLogFilterError` causes name the parameter, the unusable
    submitted values, and where the service owns the vocabulary, the
    canonical accepted values. A failure with no safely actionable detail
    -- an unknown internal one -- is skipped rather than blanking the
    whole payload, and none of them publishes Pydantic context or input:
    only redacted, bounded scalars reach ``details``.
    """

    failed_filters = []
    for validation_error in error.errors():
        cause = (validation_error.get("ctx") or {}).get("error")
        facts = _game_log_rejected_filter(cause, validation_error, filters, args)
        if isinstance(facts, list):
            failed_filters.extend(facts)
        elif facts is not None:
            failed_filters.append(facts)
    if not failed_filters:
        return None
    return {"filters": failed_filters}


@game_bp.route("/seasons", methods=["GET"])
@require_auth
def get_game_log_seasons():
    """Return the seasons whose game logs are readable, newest first."""
    try:
        return jsonify(game_service.list_seasons())
    except SQLAlchemyError as error:
        raise ProviderUnavailableError(detail=error) from error


def _filtered_logs(player_name: str, query: GameLogQuery, *, selected: bool = False) -> dict[str, Any]:
    """Run one game-log query, mapping failures to the public error contract.

    A ``selected`` season is a Selected Season (crf04/statsplus#330): it may
    read an Unpublished Season and adds ``season_context``; one that is not
    offered is refused, never answered from another season.  The ladder
    never selects; a link read without an account selects (``_link_logs``).
    """
    service = game_service
    if selected:
        injected = get_dependencies().game_service
        scoped = season_scoped(injected, query.season_filter)
        service = game_service if scoped is injected else scoped
    try:
        return service.get_filtered_logs(player_name, query)
    except SeasonUnavailable as error:
        raise SelectedSeasonUnavailableError(
            selected_season=error.season, published_season=error.published_season
        ) from error
    except requests.exceptions.Timeout as error:
        raise ProviderUnavailableError(
            "The upstream stats provider timed out. Please try again shortly.",
            detail=error,
        ) from error
    except requests.exceptions.RequestException as error:
        raise ProviderUnavailableError(detail=error) from error
    except ResourceNotFoundError:
        raise
    except ValueError as error:
        if "No matching player found" in str(error):
            raise ResourceNotFoundError("The requested player was not found.", detail=error) from error
        raise InvalidInputError("The game log request is invalid.", detail=error) from error


@game_bp.route("/game_logs", methods=["GET"])
@require_auth_optional_allow_waitlisted
def get_game_logs():
    """Game logs for anyone with a Log Workspace link (crf04/statsplus#381).

    Only an admitted caller (signed in, not waitlisted) gets the full answer.
    Anyone else gets the shared-link view: each posted line without prices
    and no research action counted. Any offered season reads for anyone, so a
    link to the season after the Published Season loads as its sender saw it.
    """
    admitted = _admitted(get_current_user())
    player_name, query = _parse_game_log_filters()
    selected_season = request.args.get("season_filter") is not None
    if not admitted:
        g.research_action = False
        logs = _link_logs(player_name, query, named=selected_season)
    else:
        logs = _filtered_logs(player_name, query, selected=selected_season)
    if not admitted and logs.get("posted_line") is not None:
        logs = {**logs, "posted_line": without_prices(logs["posted_line"])}
    return jsonify(logs)


def _admitted(viewer: dict[str, Any] | None) -> bool:
    """Signed in and known not to be waitlisted.

    A failed waitlist lookup is not admission: the read still answers, without
    prices, rather than showing prices to a caller it could not place.
    """

    if viewer is None:
        return False
    try:
        return not is_waitlisted(viewer)
    except Exception as error:
        logger.warning("Could not resolve access status for a game-log read: %s", error)
        return False


_PLAYER_GAME_LOGS = "player_game_logs"


def _slate_today() -> date:
    return slate_date_for_instant(datetime.now(UTC))


def _page_season() -> str | None:
    """The season a link naming none opens on for a reader who cannot choose one.

    The season after the Published Season once today falls in it, as the
    signed-in Workspace defaults to (crf04/statsplus#348); ``None`` before
    then, under an ``NBA_CURRENT_SEASON`` pin, or when no publication reader
    can select it.
    """

    reader = getattr(game_service, "publication_reader", None)
    if getattr(reader, "captures_published_season", False) is not True or season_is_pinned(
        game_service.settings
    ):
        return None
    published = reader.last_published_season()
    if published is None:
        return None
    upcoming = next_season(published)
    return upcoming if upcoming <= current_nba_season(_slate_today()) else None


def _link_logs(player_name: str, query: GameLogQuery, *, named: bool) -> dict[str, Any]:
    """A link's game logs as a reader without an account sees them (crf04/statsplus#477).

    Any offered season it names reads as selected; with none it reads the
    page season, falling back to the Published Season while that season has
    no game logs to serve.
    """

    season = None if named else _page_season()
    if season is not None:
        try:
            return _filtered_logs(
                player_name, query.model_copy(update={"season_filter": season}), selected=True
            )
        except SelectedSeasonUnavailableError:
            pass
    return _filtered_logs(player_name, query, selected=named)


def _offered(season: str) -> bool:
    """Whether a selection of ``season`` serves game logs, from their labels alone."""

    reader = game_service.publication_reader.for_season(season)
    try:
        reader.snapshot(
            (_PLAYER_GAME_LOGS,),
            season=ReadSeason(season, requested=season),
            projection_only_keys=frozenset({_PLAYER_GAME_LOGS}),
        )
    except SeasonUnavailable:
        return False
    return True


def _preview_query_from(args: Any) -> tuple[str, GameLogQuery]:
    """Parse a preview's link to the season ``_link_logs`` would read for it.

    The season is resolved, and a named one that is not offered refused,
    before the facts cache, so a card is keyed by the season it draws and no
    cached card stands in for a season no longer offered.
    """

    player_name, query = _game_log_query_from(args)
    named = args.get("season_filter") is not None
    season = query.season_filter if named else _page_season()
    reader = getattr(game_service, "publication_reader", None)
    if season is None or getattr(reader, "captures_published_season", False) is not True:
        return player_name, query
    if _offered(season):
        return player_name, query.model_copy(update={"season_filter": season})
    if named:
        raise SelectedSeasonUnavailableError(
            selected_season=season, published_season=reader.last_published_season()
        )
    return player_name, query


def _preview_logs(player_name: str, query: GameLogQuery) -> dict[str, Any]:
    selected = request.args.get("season_filter") is not None or query.season_filter != _default_season()
    return _filtered_logs(player_name, query, selected=selected)


@game_bp.route("/game_logs/preview.png", methods=["GET"])
def get_game_log_preview():
    """The link preview image of a game-log link, anonymously (crf04/statsplus#285)."""
    line_type = parse_line_type(request.args.get("line_type"))
    link_line = parse_line(request.args.get("line"))
    previews = current_app.extensions.setdefault(
        "game_log_previews",
        GameLogPreviewService(
            parse=_preview_query_from, logs=_preview_logs, redis_client=get_dependencies().redis_client
        ),
    )
    image = previews.render(request.args, line_type, link_line)
    return Response(image.png, mimetype="image/png", headers={"Cache-Control": image.cache_control})


def _matchup_slate_previews() -> MatchupSlatePreviewService:
    return current_app.extensions.setdefault(
        "matchup_slate_previews",
        MatchupSlatePreviewService(
            edges=slate_edges_service,
            slates=slate_service,
            redis_client=get_dependencies().redis_client,
        ),
    )


def _preview_arguments(allowed: frozenset[str], description: str) -> dict[str, str]:
    """The preview's single-valued parameters; any other, or a repeated one, is a 400."""
    unknown = sorted(set(request.args) - allowed)
    repeated = sorted(name for name in request.args if len(request.args.getlist(name)) != 1)
    if unknown or repeated:
        raise InvalidInputError(
            f"The {description} preview parameters are invalid.",
            public_details={"parameters": [sanitize_public_value(name) for name in unknown or repeated]},
        )
    return {name: request.args[name] for name in request.args}


@game_bp.route("/slate/preview.png", methods=["GET"])
def get_slate_preview():
    """The link preview image of a Slate link, anonymously (crf04/statsplus#320)."""
    arguments = _preview_arguments(frozenset({"date", "v"}), "slate")
    image = _matchup_slate_previews().slate(arguments.get("date"))
    return Response(image.png, mimetype="image/png", headers={"Cache-Control": image.cache_control})


@game_bp.route("/matchup/preview.png", methods=["GET"])
def get_matchup_preview():
    """The link preview image of a Matchup link, anonymously (crf04/statsplus#320)."""
    game_id = _preview_arguments(frozenset({"game_id", "v"}), "matchup").get("game_id")
    if game_id is None or _NBA_GAME_ID.fullmatch(game_id) is None:
        raise InvalidInputError(
            "game_id must be a ten-digit NBA game id.",
            public_details={"parameters": ["game_id"]},
        )
    image = _matchup_slate_previews().matchup(game_id)
    return Response(image.png, mimetype="image/png", headers={"Cache-Control": image.cache_control})


_PREVIEW_ENDPOINTS = frozenset(
    {"games.get_game_log_preview", "games.get_slate_preview", "games.get_matchup_preview"}
)


@game_bp.after_request
def _refusals_of_the_preview_are_not_cached(response):
    if request.endpoint in _PREVIEW_ENDPOINTS and response.status_code != 200:
        response.headers["Cache-Control"] = "no-store"
    return response


def _invalid_rotation(*parameters: str, accepted: str | None = None) -> InvalidInputError:
    names = ", ".join(parameters)
    return InvalidInputError(
        f"The rotation parameters are invalid: {names}{'' if accepted is None else f' ({accepted})'}.",
        public_details={
            **next(({"parameter": name} for name in ("without", "with") if name in parameters), {}),
            "parameters": list(parameters),
        },
    )


@game_bp.route("/rotation", methods=["GET"])
@require_auth
def get_rotation():
    """Starters, minutes and on-court stints for one player, one team, or one game."""
    unknown = sorted(set(request.args) - _ROTATION_PARAMETERS)
    if unknown:
        raise _invalid_rotation(*(sanitize_public_value(name) for name in unknown))
    selectors = [name for name in _ROTATION_SELECTORS if name in request.args]
    if len(selectors) != 1:
        raise _invalid_rotation(*(selectors or _ROTATION_SELECTORS))
    (selector,) = selectors
    if "player_team" in request.args and selector != "player_name":
        raise _invalid_rotation("player_team")
    if "date" in request.args and selector != "team":
        raise _invalid_rotation("date")
    for name in request.args:
        if name not in _ROTATION_NAME_LISTS and len(request.args.getlist(name)) != 1:
            raise _invalid_rotation(name)
    with_ = request.args.getlist("with")
    without = request.args.getlist("without")
    for name, names in (("with", with_), ("without", without)):
        if names and selector == "game_id":
            raise _invalid_rotation(name)
        if names and "last_n" in request.args:
            raise _invalid_rotation("last_n", name)
        if any(not typed.strip() for typed in names):
            raise _invalid_rotation(name)
    game_logs = False
    if "game_logs" in request.args:
        if not (with_ or without or selector == "team") or request.args["game_logs"] not in ("true", "false"):
            raise _invalid_rotation("game_logs")
        game_logs = request.args["game_logs"] == "true"
    if selector == "game_id":
        extras = [name for name in ("last_n", "season") if name in request.args]
        if extras:
            raise _invalid_rotation(*extras)
        if _NBA_GAME_ID.fullmatch(request.args["game_id"]) is None:
            raise _invalid_rotation("game_id")
        return jsonify(rotation_service.get_game_rotation(game_id=request.args["game_id"]))
    last_n = _ROTATION_DEFAULT_LAST_N
    if "last_n" in request.args:
        submitted = request.args["last_n"]
        if _LAST_N.fullmatch(submitted) is None or not 1 <= int(submitted) <= _ROTATION_MAX_LAST_N:
            raise _invalid_rotation("last_n", accepted=f"a whole number from 1 to {_ROTATION_MAX_LAST_N}")
        last_n = int(submitted)
    season = request.args.get("season")
    if season is not None:
        try:
            if validate_canonical_season(season) != season:
                raise ValueError(season)
        except ValueError:
            raise _invalid_rotation("season") from None
    value = request.args[selector]
    if selector == "team":
        if _TRICODE.fullmatch(value) is None:
            raise _invalid_rotation("team")
        day = None
        if "date" in request.args:
            try:
                day = date.fromisoformat(request.args["date"])
            except ValueError:
                raise _invalid_rotation("date") from None
            if day.isoformat() != request.args["date"]:
                raise _invalid_rotation("date")
        return jsonify(
            rotation_service.get_team_rotation(
                team=value.upper(),
                last_n=last_n,
                season=season,
                with_=with_,
                without=without,
                game_logs=game_logs,
                day=day,
            )
        )
    if not value.strip():
        raise _invalid_rotation("player_name")
    player_team = request.args.get("player_team")
    if player_team is not None:
        if _TRICODE.fullmatch(player_team) is None:
            raise _invalid_rotation("player_team")
        player_team = player_team.upper()
    return jsonify(
        rotation_service.get_player_rotation(
            player_name=value,
            player_team=player_team,
            last_n=last_n,
            season=season,
            with_=with_,
            without=without,
            game_logs=game_logs,
        )
    )


#: The ladder answers this season and no other (crf04/statsplus#217): its
#: Filter Sets pin it, so the answer never follows the published default and
#: is computed once per process.
_LADDER_SEASON = "2025-26"
#: The backend-owned Filter Sets behind the home page ladder, in order. Each
#: is a set of ``/api/games/game_logs`` parameters (crf04/statsplus#211).
_LADDER_RUNGS = (
    ("start", (("player_name", "Jalen Johnson"), ("season_filter", _LADDER_SEASON))),
    (
        "narrow",
        (
            ("player_name", "Jalen Johnson"),
            ("players_off[]", "Trae Young"),
            ("season_filter", _LADDER_SEASON),
        ),
    ),
    (
        "stack",
        (
            ("player_name", "Jalen Johnson"),
            ("players_off[]", "Trae Young"),
            ("teams_against[]", "OPP_PTS"),
            ("rank_filter[]", "10"),
            ("minutes_filter", "25,48"),
            ("season_filter", _LADDER_SEASON),
        ),
    ),
)


class _LadderMemo:
    """The successful ladder answer of one application, computed at most once.

    A failure raises out of the computation and stores nothing, and so does an
    answer with an empty rung (a deployment that has not published the season
    yet), so only a complete answer is permanent.  One lock covers the
    computation, so concurrent first requests compute it once.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._answer: dict[str, Any] | None = None

    def get(self, compute) -> dict[str, Any]:
        with self._lock:
            if self._answer is None:
                answer = compute()
                if all(rung["games"] for rung in answer["rungs"]):
                    self._answer = answer
                return answer
            return self._answer


def _compute_ladder() -> dict[str, Any]:
    rungs = []
    for rung_id, parameters in _LADDER_RUNGS:
        player_name, query = _game_log_query_from(MultiDict(parameters))
        result = _filtered_logs(player_name, query)
        logs = result["game_logs"]
        averages = result["averages"]
        rungs.append(
            {
                "id": rung_id,
                "points": float(averages[0]["PTS"]) if logs and averages else None,
                "games": len(logs),
                "series": [log["PTS"] for log in logs],
            }
        )
    return {"rungs": rungs}


@game_bp.route("/ladder", methods=["GET"])
def get_ladder():
    """Return the points answer of each home page ladder rung, anonymously."""
    if request.args:
        raise InvalidInputError("The ladder takes no query parameters.")
    memo = current_app.extensions.setdefault("ladder_memo", _LadderMemo())
    return jsonify(memo.get(_compute_ladder))
