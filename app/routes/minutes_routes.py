"""Signed-in reads of pushed Minutes Slates (crf04/statsplus#534).

The owner pushes each date's document through ``PUT
/api/admin/minutes/slates/<date>``; these routes serve the index and one
date's document exactly as pushed.
"""

from flask import Blueprint, Response, jsonify

from app.domain.minutes_slate import parse_slate_date
from app.errors import route_error_boundary
from app.utils.auth import require_auth

from ._service_proxy import CurrentAppService

minutes_bp = Blueprint("minutes", __name__)

minutes_slate_service = CurrentAppService("minutes_slate")


@minutes_bp.route("/slates", methods=["GET"])
@require_auth
@route_error_boundary("Failed to list the Minutes Slates.")
def list_minutes_slates():
    return jsonify(minutes_slate_service.index())


@minutes_bp.route("/slates/<slate_date>", methods=["GET"])
@require_auth
@route_error_boundary("Failed to read the Minutes Slate.")
def get_minutes_slate(slate_date):
    document = minutes_slate_service.read(parse_slate_date(slate_date))
    return Response(document, mimetype="application/json")
