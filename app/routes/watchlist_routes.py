"""The caller's watchlist and what changed for it since the last check (crf04/statsplus#558).

Contract: crf04/statsplus ``docs/contracts/watchlist-changes.md``.
"""

from flask import Blueprint, jsonify, request

from app.errors import AuthenticationRequiredError, route_error_boundary
from app.services.watchlist import player_references
from app.utils.auth import get_current_user, require_auth

from ._service_proxy import CurrentAppService

watchlist_bp = Blueprint("watchlist", __name__)

watchlist_service = CurrentAppService("watchlist")


def _uid():
    current_user = get_current_user()
    if not current_user:
        raise AuthenticationRequiredError()
    return current_user["uid"]


@watchlist_bp.route("/watchlist", methods=["GET"])
@require_auth
@route_error_boundary("Failed to read the watchlist.")
def get_watchlist():
    return jsonify(watchlist_service.watchlist(_uid()))


@watchlist_bp.route("/watchlist", methods=["POST"])
@require_auth
@route_error_boundary("Failed to add to the watchlist.")
def watch_players():
    return jsonify(watchlist_service.add(_uid(), player_references(request.get_json(silent=True))))


@watchlist_bp.route("/watchlist/remove", methods=["POST"])
@require_auth
@route_error_boundary("Failed to remove from the watchlist.")
def unwatch_players():
    return jsonify(watchlist_service.remove(_uid(), player_references(request.get_json(silent=True))))


@watchlist_bp.route("/changes", methods=["POST"])
@require_auth
@route_error_boundary("Failed to read what changed.")
def get_changes():
    body = request.get_json(silent=True) if request.get_data() else {}
    return jsonify(watchlist_service.changes(_uid(), body))
