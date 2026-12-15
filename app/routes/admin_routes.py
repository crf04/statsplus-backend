"""Admin routes for the beta sign-up switch, the waitlist, research activity, reports and Minutes Slates."""

import re
from datetime import date

from flask import Blueprint, jsonify, request

from app.domain.minutes_slate import parse_slate_date
from app.errors import InvalidInputError, route_error_boundary
from app.models.user import ACCESS_ACTIVE, ACCESS_WAITLISTED
from app.services.research_activity import report_id
from app.utils.auth import require_admin

from ._service_proxy import CurrentAppService

admin_bp = Blueprint("admin", __name__)

user_service = CurrentAppService("user")
research_activity_service = CurrentAppService("research_activity")
report_service = CurrentAppService("report")
minutes_slate_service = CurrentAppService("minutes_slate")

_LISTABLE_STATUSES = (ACCESS_WAITLISTED, ACCESS_ACTIVE)


@admin_bp.route("/signups", methods=["GET"])
@require_admin
@route_error_boundary("Failed to read the sign-up setting.")
def get_signups():
    return jsonify({"open": user_service.get_signups_open()})


@admin_bp.route("/signups", methods=["PUT"])
@require_admin
@route_error_boundary("Failed to update the sign-up setting.")
def put_signups():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("open"), bool):
        raise InvalidInputError('Body must be {"open": true|false}.')
    return jsonify({"open": user_service.set_signups_open(body["open"])})


@admin_bp.route("/users", methods=["GET"])
@require_admin
@route_error_boundary("Failed to list users.")
def list_users():
    status = request.args.get("status", ACCESS_WAITLISTED)
    if status not in _LISTABLE_STATUSES:
        raise InvalidInputError("status must be 'waitlisted' or 'active'.")
    return jsonify({"users": user_service.list_users_by_access_status(status)})


@admin_bp.route("/users/<uid>/admit", methods=["POST"])
@require_admin
@route_error_boundary("Failed to admit the user.")
def admit_user(uid):
    return jsonify({"uid": uid, "status": user_service.admit_user(uid)})


@admin_bp.route("/users/<uid>/cohort", methods=["PUT"])
@require_admin
@route_error_boundary("Failed to update the cohort.")
def put_cohort(uid):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or "cohort" not in body:
        raise InvalidInputError('Body must be {"cohort": "internal" | "friend" | "friend_of_friend" | null}.')
    return jsonify(
        {
            "uid": uid,
            "cohort": research_activity_service.set_cohort(uid, body["cohort"]),
            "report_id": report_id(uid),
        }
    )


@admin_bp.route("/research-activity", methods=["GET"])
@require_admin
@route_error_boundary("Failed to build the research activity report.")
def get_research_activity():
    unknown = sorted(set(request.args) - {"as_of"})
    if unknown:
        raise InvalidInputError("Only as_of (YYYY-MM-DD) is accepted.")
    as_of = request.args.get("as_of")
    if as_of is not None:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of) is None:
            raise InvalidInputError("as_of must be a YYYY-MM-DD date.")
        try:
            as_of = date.fromisoformat(as_of)
        except ValueError as error:
            raise InvalidInputError("as_of must be a valid date.") from error
    return jsonify(research_activity_service.report(as_of=as_of))


@admin_bp.route("/users/<uid>/public-handle", methods=["PUT"])
@require_admin
@route_error_boundary("Failed to update the public handle.")
def put_public_handle(uid):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or "public_handle" not in body:
        raise InvalidInputError('Body must be {"public_handle": "handle" | null}.')
    return jsonify(
        {"uid": uid, "public_handle": report_service.set_public_handle(uid, body["public_handle"])}
    )


@admin_bp.route("/reports/<report_id>/takedown", methods=["POST"])
@require_admin
@route_error_boundary("Failed to take the report down.")
def take_down_report(report_id):
    return jsonify({"success": True, "report": report_service.take_down(report_id)})


@admin_bp.route("/reports/<report_id>/featured", methods=["PUT"])
@require_admin
@route_error_boundary("Failed to update the Featured report.")
def put_report_featured(report_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("featured"), bool):
        raise InvalidInputError('Body must be {"featured": true|false}.')
    return jsonify({"success": True, "report": report_service.set_featured(report_id, body["featured"])})


@admin_bp.route("/minutes/slates/<slate_date>", methods=["PUT"])
@require_admin
@route_error_boundary("Failed to store the Minutes Slate.")
def put_minutes_slate(slate_date):
    try:
        document = request.get_json(silent=True)
    except RecursionError as error:
        raise InvalidInputError("body is nested too deeply.", public_details={"path": "body"}) from error
    minutes_slate_service.store(parse_slate_date(slate_date), document)
    return jsonify({"date": slate_date, "stored": True})
