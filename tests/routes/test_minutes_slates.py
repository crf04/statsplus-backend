"""Minutes Slates (crf04/statsplus#534): the admin push, the index and one date's read.

The routes run against the real :class:`MinutesSlateService` on a migrated
SQLite database; only Firebase token verification is replaced.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text

from app.migrations import run_migrations
from app.models.user import User
from app.services.minutes_slates import MinutesSlateService
from tests.support.minutes_slate import minutes_slate

FIRST_PUSH = datetime(2026, 12, 10, 16, 0, 1, tzinfo=UTC)


class Clock:
    """Moves one second per reading, so every push has its own time."""

    def __init__(self):
        self.now = datetime(2026, 12, 10, 16, 0, tzinfo=UTC)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


@pytest.fixture
def engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'minutes.db'}")
    run_migrations(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def service(engine, dependencies):
    service = MinutesSlateService(engine, clock=Clock())
    dependencies.minutes_slate_service = service
    return service


@pytest.fixture
def signed_in(authenticate, service):
    def _signed_in(*, admin=False, waitlisted=False):
        db_user = (
            User(firebase_uid="u", email="u@example.com", access_status="waitlisted") if waitlisted else None
        )
        return authenticate(claims={"uid": "u", **({"admin": True} if admin else {})}, db_user=db_user)

    return _signed_in


def _push(client, headers, document, path_date=None):
    return client.put(
        f"/api/admin/minutes/slates/{path_date or document['date']}", json=document, headers=headers
    )


def _rows(engine):
    with engine.connect() as connection:
        return connection.execute(
            text("SELECT slate_date, document, updated_at FROM minutes_slates ORDER BY slate_date")
        ).all()


# --- push -------------------------------------------------------------------------


def test_a_push_stores_the_document_and_reads_back_exactly(client, signed_in):
    admin = signed_in(admin=True)

    pushed = _push(client, admin, minutes_slate())
    read = client.get("/api/minutes/slates/2026-12-10", headers=signed_in())

    assert pushed.status_code == 200
    assert pushed.get_json() == {"date": "2026-12-10", "stored": True}
    assert read.status_code == 200
    assert read.mimetype == "application/json"
    assert json.loads(read.get_data(as_text=True)) == minutes_slate()
    # Whole-number floats stay floats, as pushed.
    assert '"hi":26.0,"l5":21.3,"lo":14.0,"min":20.0' in read.get_data(as_text=True)


def test_pushing_the_same_document_twice_leaves_one_identical_row(client, signed_in, engine):
    admin = signed_in(admin=True)

    assert _push(client, admin, minutes_slate()).status_code == 200
    first = _rows(engine)
    assert _push(client, admin, minutes_slate()).status_code == 200

    assert len(first) == 1
    assert _rows(engine) == first
    assert first[0].updated_at.startswith("2026-12-10 16:00:01")


def test_a_second_push_replaces_the_date_and_its_push_time(client, signed_in, engine):
    admin = signed_in(admin=True)
    unfinished = minutes_slate(finished=False)
    _push(client, admin, unfinished)

    _push(client, admin, minutes_slate())

    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0].updated_at.startswith("2026-12-10 16:00:02")
    read = client.get("/api/minutes/slates/2026-12-10", headers=signed_in())
    assert read.get_json()["finished"] is True
    assert read.get_json()["score"] == {
        "players": 251,
        "read": 4.02,
        "l5": 4.27,
        "flags": 34,
        "flag_hits": 25,
    }


def test_a_path_date_that_differs_from_the_document_date_is_refused(client, signed_in, engine):
    response = _push(client, signed_in(admin=True), minutes_slate(), path_date="2026-12-11")

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_input"
    assert response.get_json()["error"]["details"] == {"path": "date"}
    assert _rows(engine) == []


@pytest.mark.parametrize("path_date", ["2026-13-01", "20261210", "latest"])
def test_a_malformed_path_date_is_refused(client, signed_in, path_date):
    response = _push(client, signed_in(admin=True), minutes_slate(), path_date=path_date)

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_input"


def test_an_invalid_document_is_refused_whole_naming_the_first_failing_path(client, signed_in, engine):
    document = minutes_slate()
    document["teams"]["CHI"]["scenarios"][1]["players"][0]["lo"] = 27.0
    document["flags"][0]["team"] = "XXX"

    response = _push(client, signed_in(admin=True), document)

    assert response.status_code == 400
    error = response.get_json()["error"]
    assert error["code"] == "invalid_input"
    assert error["details"] == {"path": "teams.CHI.scenarios[1].players[0].lo"}
    assert _rows(engine) == []


def test_a_body_that_is_not_json_is_refused(client, signed_in):
    response = client.put(
        "/api/admin/minutes/slates/2026-12-10",
        data="not json",
        content_type="application/json",
        headers=signed_in(admin=True),
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["details"] == {"path": "body"}


def test_a_deeply_nested_body_is_refused_not_crashed(client, signed_in, engine):
    response = client.put(
        "/api/admin/minutes/slates/2026-12-10",
        data="[" * 5000 + "0" + "]" * 5000,
        content_type="application/json",
        headers=signed_in(admin=True),
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["details"] == {"path": "body"}
    assert _rows(engine) == []


def test_pushing_needs_a_token_and_the_admin_claim(client, signed_in, engine):
    signed_in()

    anonymous = client.put("/api/admin/minutes/slates/2026-12-10", json=minutes_slate())
    not_admin = _push(client, signed_in(), minutes_slate())

    assert anonymous.status_code == 401
    assert not_admin.status_code == 403
    assert not_admin.get_json()["error"]["code"] == "forbidden"
    assert _rows(engine) == []


# --- reads ------------------------------------------------------------------------


def test_the_index_lists_dates_newest_first_with_the_weighted_record(client, signed_in):
    admin = signed_in(admin=True)
    _push(client, admin, minutes_slate("2026-12-14", finished=False))
    _push(
        client,
        admin,
        minutes_slate(
            "2026-12-13", score={"players": 114, "read": 4.19, "l5": 4.72, "flags": 2, "flag_hits": 2}
        ),
    )
    _push(client, admin, minutes_slate("2026-12-10"))
    _push(
        client,
        admin,
        minutes_slate(
            "2026-12-11", score={"players": 10, "read": None, "l5": 5.0, "flags": 1, "flag_hits": 0}
        ),
    )
    _push(
        client,
        admin,
        minutes_slate(
            "2026-12-12", score={"players": 0, "read": None, "l5": None, "flags": 0, "flag_hits": 0}
        ),
    )

    response = client.get("/api/minutes/slates", headers=signed_in())

    assert response.status_code == 200
    assert response.get_json() == {
        "dates": [
            {"date": "2026-12-14", "games": 2, "flags": 1, "score": None},
            {
                "date": "2026-12-13",
                "games": 2,
                "flags": 1,
                "score": {"players": 114, "read": 4.19, "l5": 4.72, "flags": 2, "flag_hits": 2},
            },
            {
                "date": "2026-12-12",
                "games": 2,
                "flags": 1,
                "score": {"players": 0, "read": None, "l5": None, "flags": 0, "flag_hits": 0},
            },
            {
                "date": "2026-12-11",
                "games": 2,
                "flags": 1,
                "score": {"players": 10, "read": None, "l5": 5.0, "flags": 1, "flag_hits": 0},
            },
            {
                "date": "2026-12-10",
                "games": 2,
                "flags": 1,
                "score": {"players": 251, "read": 4.02, "l5": 4.27, "flags": 34, "flag_hits": 25},
            },
        ],
        # read: (114 * 4.19 + 251 * 4.02) / 365 = 4.0731; the 12-11 date carries no read.
        # l5: (114 * 4.72 + 10 * 5.0 + 251 * 4.27) / 375 = 4.4263.
        "record": {"players": 375, "read": 4.07, "l5": 4.43, "flags": 37, "flag_hits": 27},
    }


def test_the_index_with_nothing_stored_is_the_empty_state(client, signed_in):
    response = client.get("/api/minutes/slates", headers=signed_in())

    assert response.status_code == 200
    assert response.get_json() == {
        "dates": [],
        "record": {"players": 0, "read": None, "l5": None, "flags": 0, "flag_hits": 0},
    }


def test_a_date_without_a_document_is_not_found(client, signed_in):
    response = client.get("/api/minutes/slates/2026-12-10", headers=signed_in())

    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "not_found"


def test_a_malformed_read_date_is_refused(client, signed_in):
    response = client.get("/api/minutes/slates/2026-02-30", headers=signed_in())

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "invalid_input"


@pytest.mark.parametrize("path", ["/api/minutes/slates", "/api/minutes/slates/2026-12-10"])
def test_reads_need_a_token_and_refuse_the_waitlisted(client, signed_in, path):
    waitlisted = signed_in(waitlisted=True)

    anonymous = client.get(path)
    refused = client.get(path, headers=waitlisted)

    assert anonymous.status_code == 401
    assert refused.status_code == 403
    assert refused.get_json()["error"]["code"] == "waitlisted"
