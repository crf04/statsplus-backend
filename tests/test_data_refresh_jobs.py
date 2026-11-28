"""Offline tests for durable data-refresh jobs and atomic publication.

All tests use temporary SQLite databases and patched refresh callables, so the
bundled ``nba_play_types.db`` fixture and external providers are never touched.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from threading import Barrier, Event, Thread

import pandas as pd
import pytest
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.errors import DuplicateOperationError, ProviderUnavailableError
from app.migrations import run_migrations
from app.models.job import (
    JOB_STATUS_FAILED,
    JOB_STATUS_QUEUED,
    JOB_STATUS_SUCCEEDED,
    DataRefreshJob,
)
from app.services.job_service import (
    DEFAULT_FAILURE_SUMMARY,
    DataRefreshJobService,
    SynchronousExecutor,
    adapt_zero_arg_handler,
    build_default_refresh_handlers,
)
from app.services.table_publisher import AtomicTablePublisher, TablePublicationError
from app.utils import telemetry


def _fixed_clock() -> datetime:
    return datetime(2025, 1, 15, 12, 0, 0, tzinfo=UTC)


def test_default_refresh_builder_injects_fail_closed_legacy_fence(job_engine, monkeypatch):
    from types import SimpleNamespace

    import app.services.data_service as data_service_module
    from app.services.collection_control import PublicationService

    PublicationService(job_engine).register_stream(
        "traditional_opponent_season",
        provider="ledger",
        owner="railway",
        required_observations=(),
        publication_strategy="replace",
        enabled=True,
    )
    captured = {}

    class FakeDataService:
        def __init__(self, engine, **kwargs):
            captured.update(kwargs)

        def update_all_data(self, **kwargs):
            return True

        fetch_players_with_teams = update_all_data

        def fetch_PBP_data(self, *args, **kwargs):
            return True

    monkeypatch.setattr(data_service_module, "DataService", FakeDataService)
    build_default_refresh_handlers(
        job_engine,
        SimpleNamespace(),
        player_service=SimpleNamespace(store_player_information=lambda: True),
    )

    with pytest.raises(Exception, match="legacy_write_fenced"):
        captured["write_fence"].assert_writable("traditional_opponent_season")


@pytest.fixture
def job_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.sqlite3'}")
    run_migrations(engine)
    return engine


@pytest.fixture
def job_service(job_engine):
    return DataRefreshJobService(
        job_engine,
        executor=SynchronousExecutor(),
        clock=_fixed_clock,
        handlers={
            "update_database": adapt_zero_arg_handler(lambda: True),
        },
    )


@pytest.fixture
def publisher_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'publication.sqlite3'}")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE alpha (value TEXT)"))
        connection.execute(text("INSERT INTO alpha VALUES ('old-alpha')"))
        connection.execute(text("CREATE TABLE beta (value TEXT)"))
        connection.execute(text("INSERT INTO beta VALUES ('old-beta')"))
    return engine


# --- Job lifecycle -----------------------------------------------------------


def test_start_records_queued_then_completes(job_service):
    queued = job_service.start("update_database")

    assert queued["status"] == JOB_STATUS_QUEUED
    assert queued["operation"] == "update_database"
    assert queued["job_id"]
    assert queued["created_at"]

    completed = job_service.get(queued["job_id"])
    assert completed["status"] == JOB_STATUS_SUCCEEDED
    assert completed["progress"] == 1.0
    assert completed["progress_note"] == "Completed"
    assert completed["started_at"] is not None
    assert completed["finished_at"] is not None
    assert completed["failure_summary"] is None


def test_duplicate_active_operation_is_rejected(job_service, job_engine):
    from app.models.job import DataRefreshJob

    with Session(job_engine) as session:
        session.add(
            DataRefreshJob(
                job_id="active-job",
                operation="update_database",
                status="running",
                created_at=_fixed_clock(),
            )
        )
        session.commit()

    with pytest.raises(DuplicateOperationError) as raised:
        job_service.start("update_database")

    assert raised.value.status_code == 409
    assert raised.value.code == "duplicate_active_operation"


def test_provider_failure_records_safe_public_summary(job_service):
    def fail_refresh():
        raise ProviderUnavailableError(detail="stats.nba.com token=super-secret")

    failing_service = DataRefreshJobService(
        engine=job_service._engine,
        executor=SynchronousExecutor(),
        clock=_fixed_clock,
        handlers={"update_database": adapt_zero_arg_handler(fail_refresh)},
    )
    queued = failing_service.start("update_database")

    final = job_service.get(queued["job_id"])
    assert final["status"] == JOB_STATUS_FAILED
    assert final["finished_at"] is not None
    assert final["failure_summary"] == ProviderUnavailableError().public_message
    assert "super-secret" not in final["failure_summary"]


def test_unexpected_failure_collapses_to_stable_summary(job_service):
    def fail_refresh():
        raise RuntimeError("provider-secret-traceback")

    failing_service = DataRefreshJobService(
        engine=job_service._engine,
        executor=SynchronousExecutor(),
        clock=_fixed_clock,
        handlers={"update_database": adapt_zero_arg_handler(fail_refresh)},
    )
    queued = failing_service.start("update_database")

    final = job_service.get(queued["job_id"])
    assert final["status"] == JOB_STATUS_FAILED
    assert final["failure_summary"] == DEFAULT_FAILURE_SUMMARY
    assert "provider-secret" not in final["failure_summary"]
    assert "Traceback" not in final["failure_summary"]


def test_get_unknown_job_raises_not_found(job_service):
    from app.errors import ResourceNotFoundError

    with pytest.raises(ResourceNotFoundError):
        job_service.get("missing-job")


class _ManualExecutor:
    """Executor seam that records work without running it."""

    def __init__(self):
        self.calls = []

    def submit(self, fn, *args):
        self.calls.append((fn, args))


def test_restart_recovers_expired_lease_but_not_healthy_running_job(job_engine):
    now = [_fixed_clock()]
    first_executor = _ManualExecutor()
    first = DataRefreshJobService(
        job_engine,
        executor=first_executor,
        handlers={"update_database": adapt_zero_arg_handler(lambda: True)},
        clock=lambda: now[0],
        dispatch_on_startup=False,
        start_poller=False,
    )
    queued = first.start("update_database")
    assert first.get(queued["job_id"])["status"] == "running"
    assert len(first_executor.calls) == 1

    second = DataRefreshJobService(
        job_engine,
        executor=SynchronousExecutor(),
        handlers={"update_database": adapt_zero_arg_handler(lambda: True)},
        clock=lambda: now[0],
        dispatch_on_startup=False,
        start_poller=False,
    )
    assert second.dispatch_once() == 0

    now[0] += timedelta(seconds=61)
    assert second.dispatch_once() == 1
    assert second.get(queued["job_id"])["status"] == JOB_STATUS_SUCCEEDED
    first.shutdown()
    second.shutdown()


def test_expired_worker_cannot_publish_after_reclaim(job_engine):
    """A reclaimed attempt cannot overwrite the newer fenced publication."""

    from app.models.job import DataRefreshJob

    now = [_fixed_clock()]
    old_started = Event()
    release_old = Event()
    old_executor = _ManualExecutor()

    def old_refresh(*, progress_callback, publication_fence):
        del progress_callback
        old_started.set()
        assert release_old.wait(timeout=5)
        AtomicTablePublisher(job_engine).publish(
            {"race": pd.DataFrame({"value": ["stale"]})},
            publication_fence=publication_fence,
        )

    first = DataRefreshJobService(
        job_engine,
        executor=old_executor,
        clock=lambda: now[0],
        handlers={"update_database": old_refresh},
        lease_seconds=60,
        dispatch_on_startup=False,
        start_poller=False,
    )
    queued = first.start("update_database")
    old_worker = Thread(target=old_executor.calls[0][0], args=old_executor.calls[0][1])
    old_worker.start()
    assert old_started.wait(timeout=5)

    now[0] += timedelta(seconds=61)

    def new_refresh(*, progress_callback, publication_fence):
        del progress_callback
        AtomicTablePublisher(job_engine).publish(
            {"race": pd.DataFrame({"value": ["new"]})},
            publication_fence=publication_fence,
        )

    second = DataRefreshJobService(
        job_engine,
        executor=SynchronousExecutor(),
        clock=lambda: now[0],
        handlers={"update_database": new_refresh},
        lease_seconds=60,
        dispatch_on_startup=False,
        start_poller=False,
    )
    assert second.dispatch_once() == 1

    release_old.set()
    old_worker.join(timeout=5)
    assert not old_worker.is_alive()

    with job_engine.connect() as connection:
        assert connection.execute(text("SELECT value FROM race")).scalar() == "new"

    final = second.get(queued["job_id"])
    assert final["status"] == JOB_STATUS_SUCCEEDED
    assert final["attempt_count"] == 2
    assert final["progress_note"] == "Completed"
    assert final["failure_summary"] is None

    with Session(job_engine) as session:
        row = session.get(DataRefreshJob, queued["job_id"])
        assert row is not None
        assert row.status == JOB_STATUS_SUCCEEDED
        assert row.attempt_count == 2
        assert row.lease_owner is None

    first.shutdown()
    second.shutdown()


def _fail_heartbeat_renewals(engine, times):
    """Make the next ``times`` heartbeat lease renewals hit a locked database."""

    failures = {"left": times, "fired": Event()}

    @event.listens_for(engine, "before_cursor_execute")
    def locked(conn, cursor, statement, parameters, context, executemany):
        if not threading.current_thread().name.startswith("data-refresh-heartbeat"):
            return
        if failures["left"] == 0 or not statement.startswith("UPDATE data_refresh_jobs"):
            return
        failures["left"] -= 1
        if failures["left"] == 0:
            failures["fired"].set()
        raise OperationalError(statement, parameters, sqlite3.OperationalError("database is locked"))

    return failures["fired"]


def _start_blocking_job(job_engine, now, runs, release):
    started = Event()
    executor = _ManualExecutor()

    def refresh(*, progress_callback, publication_fence):
        del publication_fence
        runs.append("first")
        started.set()
        assert release.wait(timeout=10)
        progress_callback(0.5, "Fetched")

    service = DataRefreshJobService(
        job_engine,
        executor=executor,
        clock=lambda: now[0],
        handlers={"update_database": refresh},
        lease_seconds=0.6,
        dispatch_on_startup=False,
        start_poller=False,
    )
    queued = service.start("update_database")
    worker = Thread(target=executor.calls[0][0], args=executor.calls[0][1])
    worker.start()
    assert started.wait(timeout=5)
    return service, queued["job_id"], worker


def _second_worker(job_engine, now, runs):
    return DataRefreshJobService(
        job_engine,
        executor=SynchronousExecutor(),
        clock=lambda: now[0],
        handlers={"update_database": adapt_zero_arg_handler(lambda: runs.append("second"))},
        lease_seconds=0.6,
        dispatch_on_startup=False,
        start_poller=False,
    )


def test_transient_renewal_error_keeps_the_lease_from_a_second_worker(job_engine):
    """One locked-database blip must not let another worker run the same job."""

    now = [_fixed_clock()]
    runs = []
    release = Event()
    renewal_failed = _fail_heartbeat_renewals(job_engine, times=1)
    first, job_id, worker = _start_blocking_job(job_engine, now, runs, release)
    assert renewal_failed.wait(timeout=5)

    # Fake time passes the claim's lease while the first handler still runs;
    # each real second gives its heartbeat several beats to renew.
    for _ in range(2):
        now[0] += timedelta(seconds=0.4)
        threading.Event().wait(1.0)

    second = _second_worker(job_engine, now, runs)
    assert second.dispatch_once() == 0
    assert runs == ["first"]

    release.set()
    worker.join(timeout=5)
    final = first.get(job_id)
    assert final["status"] == JOB_STATUS_SUCCEEDED
    assert final["attempt_count"] == 1
    first.shutdown()
    second.shutdown()


def test_worker_that_lost_its_lease_says_so_and_cannot_write(job_engine, caplog):
    now = [_fixed_clock()]
    runs = []
    release = Event()
    with caplog.at_level(logging.WARNING, logger="app.services.job_service"):
        first, job_id, worker = _start_blocking_job(job_engine, now, runs, release)
        now[0] += timedelta(seconds=5)
        second = _second_worker(job_engine, now, runs)
        assert second.dispatch_once() == 1

        def warned():
            return [record.levelno for record in caplog.records if job_id in record.getMessage()]

        for _ in range(50):
            if warned():
                break
            threading.Event().wait(0.1)
        finished_by_second = second.get(job_id)
        release.set()
        worker.join(timeout=5)

    assert warned() == [logging.WARNING]
    final = second.get(job_id)
    assert runs == ["first", "second"]
    assert final["status"] == JOB_STATUS_SUCCEEDED
    assert final["attempt_count"] == 2
    assert final["progress"] == 1.0
    assert final == finished_by_second
    first.shutdown()
    second.shutdown()


def test_job_that_keeps_killing_its_worker_fails_instead_of_retrying_forever(job_engine):
    """A row whose every attempt dies with its process stops being reclaimed."""

    now = [_fixed_clock()]

    def crashing_worker():
        # The handler takes its process down, so the claimed row is never
        # finished; only lease expiry tells the next process.
        return DataRefreshJobService(
            job_engine,
            executor=_ManualExecutor(),
            clock=lambda: now[0],
            handlers={"update_database": adapt_zero_arg_handler(lambda: True)},
            dispatch_on_startup=False,
            start_poller=False,
        )

    job_id = crashing_worker().start("update_database")["job_id"]
    claims = []
    for _ in range(6):
        now[0] += timedelta(seconds=61)
        claims.append(crashing_worker().dispatch_once())

    assert claims == [1, 1, 0, 0, 0, 0]
    final = crashing_worker().get(job_id)
    assert final["status"] == JOB_STATUS_FAILED
    assert final["attempt_count"] == 3
    assert final["failure_summary"] == "The data refresh stopped responding 3 times and was not retried."
    assert final["finished_at"] is not None
    assert crashing_worker().start("update_database")["status"] == JOB_STATUS_QUEUED


def test_dispatch_claim_is_atomic_across_two_workers(job_engine):
    executor = _ManualExecutor()
    seed = DataRefreshJobService(
        job_engine,
        executor=executor,
        handlers={"update_database": adapt_zero_arg_handler(lambda: True)},
        dispatch_on_startup=False,
        start_poller=False,
    )
    queued = seed.start("update_database")
    # The first service has already claimed the job.  Release it back to the
    # queue so two fresh coordinators race over the same row.
    with job_engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE data_refresh_jobs SET status='queued', "
                "lease_owner=NULL, lease_expires_at=NULL, heartbeat_at=NULL "
                "WHERE job_id=:job_id"
            ),
            {"job_id": queued["job_id"]},
        )

    barrier = Barrier(2)
    claimed = []
    services = [
        DataRefreshJobService(
            job_engine,
            executor=_ManualExecutor(),
            handlers={"update_database": adapt_zero_arg_handler(lambda: True)},
            dispatch_on_startup=False,
            start_poller=False,
        )
        for _ in range(2)
    ]

    def dispatch(service):
        barrier.wait()
        claimed.append(service.dispatch_once())

    threads = [Thread(target=dispatch, args=(service,)) for service in services]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(claimed) == [0, 1]
    seed.shutdown()
    for service in services:
        service.shutdown()


def test_worker_request_id_and_progress_are_isolated(job_engine):
    observed = []

    def refresh(progress_callback, publication_fence=None):
        del publication_fence
        observed.append(telemetry.current_request_id())
        progress_callback(0.25, "Fetched")
        progress_callback(0.75, "Transformed")
        observed.append(telemetry.current_request_id())
        return True

    service = DataRefreshJobService(
        job_engine,
        executor=SynchronousExecutor(),
        handlers={"update_database": refresh},
        clock=_fixed_clock,
        dispatch_on_startup=False,
        start_poller=False,
    )
    queued = service.start("update_database", request_id="job-request-42")
    final = service.get(queued["job_id"])

    assert observed == ["job-request-42", "job-request-42"]
    assert final["status"] == JOB_STATUS_SUCCEEDED
    assert final["progress"] == 1.0
    assert final["progress_note"] == "Completed"
    assert telemetry.current_request_id() == "-"
    service.shutdown()


# --- Atomic publication -------------------------------------------------


def test_publisher_rejects_invalid_identifiers(publisher_engine):
    publisher = AtomicTablePublisher(publisher_engine)

    with pytest.raises(TablePublicationError):
        publisher.publish({"bad name!": pd.DataFrame({"value": ["x"]})})


def test_publisher_swaps_related_tables_together(publisher_engine):
    publisher = AtomicTablePublisher(publisher_engine)

    publisher.publish(
        {
            "alpha": pd.DataFrame({"value": ["new-alpha"]}),
            "beta": pd.DataFrame({"value": ["new-beta"]}),
        }
    )

    with publisher_engine.connect() as connection:
        assert connection.execute(text("SELECT value FROM alpha")).scalar() == "new-alpha"
        assert connection.execute(text("SELECT value FROM beta")).scalar() == "new-beta"
    staging_tables = [
        name for name in inspect(publisher_engine).get_table_names() if name.startswith("__staging_")
    ]
    assert staging_tables == []


def test_publisher_rolls_back_all_tables_on_swap_failure(publisher_engine, monkeypatch):
    publisher = AtomicTablePublisher(publisher_engine)
    original_swap = publisher._swap
    swaps = 0

    def fail_second_swap(connection, staging_name, target_name):
        nonlocal swaps
        swaps += 1
        if swaps == 1:
            # The first live table has already been dropped and replaced when
            # the second swap fails; the transaction must restore it too.
            return original_swap(connection, staging_name, target_name)
        raise RuntimeError("swap failed")

    monkeypatch.setattr(publisher, "_swap", fail_second_swap)

    with pytest.raises(RuntimeError):
        publisher.publish(
            {
                "alpha": pd.DataFrame({"value": ["new-alpha"]}),
                "beta": pd.DataFrame({"value": ["new-beta"]}),
            }
        )

    assert swaps == 2

    with publisher_engine.connect() as connection:
        assert connection.execute(text("SELECT value FROM alpha")).scalar() == "old-alpha"
        assert connection.execute(text("SELECT value FROM beta")).scalar() == "old-beta"
    staging_tables = [
        name for name in inspect(publisher_engine).get_table_names() if name.startswith("__staging_")
    ]
    assert staging_tables == []


# --- DataService publication contract ----------------------------------


def test_data_service_failure_before_publication_preserves_tables(job_engine, monkeypatch):
    from app.services.data_service import DataService

    with job_engine.begin() as connection:
        connection.execute(text("CREATE TABLE player_information (id INTEGER)"))
        connection.execute(text("INSERT INTO player_information VALUES (1)"))

    service = DataService(job_engine)
    monkeypatch.setattr(
        service,
        "_collect_player_information",
        lambda: pd.DataFrame({"id": [99]}),
    )

    def fail_per36():
        raise ProviderUnavailableError(detail="per36 provider token=secret")

    monkeypatch.setattr(service, "_fetch_player_per36_stats", fail_per36)

    with pytest.raises(ProviderUnavailableError):
        service.update_all_data()

    with job_engine.connect() as connection:
        assert connection.execute(text("SELECT id FROM player_information")).scalar() == 1


def test_malformed_pbp_refresh_preserves_existing_table_and_provider_count(job_engine, monkeypatch):
    from app.services.data_service import DataService
    from app.services.pbp_stats_adapter import PBPTotalsAdapter

    columns = [
        "Name",
        "TwoPtAssists",
        "ThreePtAssists",
        "Arc3Assists",
        "Corner3Assists",
        "AtRimAssists",
        "ShortMidRangeAssists",
        "LongMidRangeAssists",
    ]
    with job_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE pbp_player_stats ("
                + ", ".join(f'"{column}" INTEGER' for column in columns)
                + ")"
            )
        )
        connection.execute(text("INSERT INTO pbp_player_stats VALUES " "('old-player', 1, 2, 3, 4, 5, 6, 7)"))

    service = DataService(job_engine)

    class MalformedResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"multi_row_table_data": [{"Name": "bad"}]}

    service.pbp_provider = PBPTotalsAdapter(
        settings=service.settings,
        session=type(
            "MalformedSession",
            (),
            {"get": lambda self, *args, **kwargs: MalformedResponse()},
        )(),
    )
    telemetry.clear_recorded_provider_events()
    jobs = DataRefreshJobService(
        job_engine,
        executor=SynchronousExecutor(),
        handlers={
            "player_pbp": lambda *, progress_callback, publication_fence: service.fetch_PBP_data(
                "player",
                progress_callback=progress_callback,
                publication_fence=publication_fence,
            )
        },
        dispatch_on_startup=False,
        start_poller=False,
    )

    queued = jobs.start("player_pbp")
    final = jobs.get(queued["job_id"])

    assert final["status"] == JOB_STATUS_FAILED
    assert telemetry.get_recorded_provider_events()[-1]["outcome"] == telemetry.OUTCOME_MALFORMED
    metrics = telemetry.snapshot_metrics()
    assert metrics["application_failures"] == {}
    with job_engine.connect() as connection:
        assert connection.execute(text("SELECT Name FROM pbp_player_stats")).scalar() == "old-player"
    jobs.shutdown()


def test_data_service_publishes_related_frames_together(job_engine, monkeypatch):
    from app.services.data_service import DataService

    service = DataService(job_engine)
    monkeypatch.setattr(
        service,
        "_collect_all_frames",
        lambda: {
            "alpha": pd.DataFrame({"value": ["a"]}),
            "beta": pd.DataFrame({"value": ["b"]}),
        },
    )

    assert service.update_all_data() is True

    with job_engine.connect() as connection:
        assert connection.execute(text("SELECT value FROM alpha")).scalar() == "a"
        assert connection.execute(text("SELECT value FROM beta")).scalar() == "b"


# --- HTTP routes with a real temporary application database -------------


@pytest.fixture
def job_app(tmp_path, monkeypatch):
    from app import create_app
    from app.routes import data_update_routes, player_routes
    from app.services.job_service import (
        DataRefreshJobService,
        SynchronousExecutor,
    )
    from app.utils.db import get_engine

    database_url = f"sqlite:///{tmp_path / 'application.sqlite3'}"
    monkeypatch.setenv("FLASK_ENV", "testing")
    monkeypatch.setenv("FIREBASE_ADMIN_DISABLED", "true")

    app = create_app(
        {
            "DATABASE_URL": database_url,
            "TESTING": True,
            "SKIP_FIREBASE_INIT": True,
            "SKIP_TABLE_CREATE": False,
        }
    )
    assert app.extensions["dependencies"].data_refresh_jobs_service._poller is None

    engine = get_engine(app.extensions["runtime_settings"])
    sync_job_service = DataRefreshJobService(
        engine,
        executor=SynchronousExecutor(),
        clock=_fixed_clock,
        handlers={
            "update_database": lambda *,
            progress_callback,
            publication_fence: data_update_routes.data_service.update_all_data(
                progress_callback=progress_callback,
                publication_fence=publication_fence,
            ),
            "player_pbp": lambda *,
            progress_callback,
            publication_fence: data_update_routes.data_service.fetch_PBP_data(
                "player",
                progress_callback=progress_callback,
                publication_fence=publication_fence,
            ),
            "opponent_pbp": lambda *,
            progress_callback,
            publication_fence: data_update_routes.data_service.fetch_PBP_data(
                "opponent",
                progress_callback=progress_callback,
                publication_fence=publication_fence,
            ),
            "fetch_players_with_teams": lambda *,
            progress_callback,
            publication_fence: data_update_routes.data_service.fetch_players_with_teams(
                progress_callback=progress_callback,
                publication_fence=publication_fence,
            ),
            "fetch_players": lambda *,
            progress_callback,
            publication_fence: player_routes.player_service.store_player_information(
                progress_callback=progress_callback,
                publication_fence=publication_fence,
            ),
        },
    )
    monkeypatch.setattr(data_update_routes, "data_jobs_service", sync_job_service)
    monkeypatch.setattr(player_routes, "player_jobs_service", sync_job_service)
    return app


def _set_token_verifier(monkeypatch, claims: dict) -> None:
    import app.utils.auth as auth

    monkeypatch.setattr(auth, "get_firebase_app", lambda: object())
    monkeypatch.setattr(
        auth,
        "verify_firebase_token",
        lambda token: {"uid": token, "email": f"{token}@example.com", **claims},
    )
    monkeypatch.setattr(
        auth.UserService,
        "create_or_update_user",
        lambda self, user_data: None,
    )


def _admin_headers(monkeypatch) -> dict[str, str]:
    _set_token_verifier(
        monkeypatch,
        {"admin": True, "role": "admin", "roles": ["admin"]},
    )
    return {"Authorization": "Bearer admin-token"}


def _user_headers(monkeypatch) -> dict[str, str]:
    _set_token_verifier(monkeypatch, {"role": "user"})
    return {"Authorization": "Bearer user-token"}


def test_job_routes_require_admin(job_app, monkeypatch):
    client = job_app.test_client()

    _set_token_verifier(monkeypatch, {})
    assert client.post("/api/data/update_database").status_code == 401
    assert client.get("/api/data/jobs/some-job").status_code == 401

    assert client.post("/api/data/update_database", headers=_user_headers(monkeypatch)).status_code == 403


def test_start_returns_202_and_status_is_visible(job_app, monkeypatch):
    from app.routes import data_update_routes

    client = job_app.test_client()
    headers = _admin_headers(monkeypatch)
    with client.application.app_context():
        monkeypatch.setattr(
            data_update_routes.data_service,
            "update_all_data",
            lambda **kwargs: True,
        )

    response = client.post("/api/data/update_database", headers=headers)

    assert response.status_code == 202
    body = response.get_json()
    assert body["status"] == "queued"
    assert body["operation"] == "update_database"
    job_id = body["job_id"]

    status = client.get(f"/api/data/jobs/{job_id}", headers=headers)
    assert status.status_code == 200
    observed = status.get_json()
    assert observed["status"] == "succeeded"
    assert observed["progress"] == 1.0
    assert observed["failure_summary"] is None


def test_duplicate_active_operation_returns_409(job_app, monkeypatch):
    from app.config.settings import get_runtime_settings
    from app.models.job import DataRefreshJob
    from app.routes import data_update_routes
    from app.utils.db import get_engine

    client = job_app.test_client()
    headers = _admin_headers(monkeypatch)
    with client.application.app_context():
        monkeypatch.setattr(data_update_routes.data_service, "update_all_data", lambda: True)

    engine = get_engine(get_runtime_settings())
    with Session(engine) as session:
        session.add(
            DataRefreshJob(
                job_id="active-job",
                operation="update_database",
                status="running",
                created_at=_fixed_clock(),
            )
        )
        session.commit()

    response = client.post("/api/data/update_database", headers=headers)

    assert response.status_code == 409
    assert response.get_json()["error"] == {
        "code": "duplicate_active_operation",
        "message": "An identical operation is already running or queued.",
    }


def test_provider_failure_job_reports_sanitized_summary(job_app, monkeypatch):
    from app.routes import data_update_routes

    client = job_app.test_client()
    headers = _admin_headers(monkeypatch)

    def fail_refresh():
        raise RuntimeError("stats.nba.com token=super-secret")

    with client.application.app_context():
        monkeypatch.setattr(
            data_update_routes.data_service,
            "update_all_data",
            fail_refresh,
        )

    response = client.post("/api/data/update_database", headers=headers)
    assert response.status_code == 202
    job_id = response.get_json()["job_id"]

    status = client.get(f"/api/data/jobs/{job_id}", headers=headers)
    assert status.status_code == 200
    observed = status.get_json()
    assert observed["status"] == "failed"
    assert observed["failure_summary"] == DEFAULT_FAILURE_SUMMARY
    assert "super-secret" not in observed["failure_summary"]
    assert "Traceback" not in observed["failure_summary"]


def test_get_unknown_job_returns_404(job_app, monkeypatch):
    client = job_app.test_client()

    response = client.get("/api/data/jobs/unknown-job", headers=_admin_headers(monkeypatch))

    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "resource_not_found"


# --- Pre-forking servers -----------------------------------------------------


def _queued_job(job_engine) -> str:
    """Persist one queued row as a previous process would have left it."""

    with Session(job_engine) as session:
        session.add(
            DataRefreshJob(
                job_id="queued-before-boot",
                operation="update_database",
                status=JOB_STATUS_QUEUED,
                created_at=_fixed_clock(),
                progress=0.0,
                attempt_count=0,
            )
        )
        session.commit()
    return "queued-before-boot"


def test_deferred_service_starts_no_thread_and_dispatches_nothing(job_engine):
    job_id = _queued_job(job_engine)
    executor = _ManualExecutor()
    # Thread objects, not idents: a short-lived thread (a rate limiter's expiry
    # timer, say) can end after this snapshot and hand its ident to the poller.
    threads_before = set(threading.enumerate())

    service = DataRefreshJobService(
        job_engine,
        executor=executor,
        handlers={"update_database": adapt_zero_arg_handler(lambda: True)},
        clock=_fixed_clock,
        dispatch_on_startup=True,
        start_poller=True,
        defer_start=True,
    )
    try:
        # A pre-fork master builds the graph but must not claim work or own
        # a thread: neither survives fork into the process serving requests.
        assert executor.calls == []
        assert service.get(job_id)["status"] == JOB_STATUS_QUEUED
        assert not set(threading.enumerate()) - threads_before

        service.start_dispatcher()

        assert len(executor.calls) == 1
        assert service.get(job_id)["status"] == "running"
        pollers = [
            thread
            for thread in threading.enumerate()
            if thread.name == "data-refresh-dispatcher" and thread not in threads_before
        ]
        assert len(pollers) == 1 and pollers[0].is_alive()

        # Idempotent within one process.
        service.start_dispatcher()
        assert len(executor.calls) == 1
    finally:
        service.shutdown()


def test_starting_the_dispatcher_logs_its_process_once(job_engine, caplog):
    """Operators confirm each pre-forked worker runs a dispatcher from logs."""

    service = DataRefreshJobService(
        job_engine,
        executor=_ManualExecutor(),
        handlers={},
        clock=_fixed_clock,
        dispatch_on_startup=False,
        start_poller=True,
        defer_start=True,
    )
    try:
        with caplog.at_level(logging.INFO, logger="app.services.job_service"):
            service.start_dispatcher()
            service.start_dispatcher()
        started = [
            record
            for record in caplog.records
            if record.getMessage().startswith("Data refresh dispatcher started")
        ]
        assert len(started) == 1
        message = started[0].getMessage()
        assert f"pid={os.getpid()}" in message
        assert f"owner={service._owner}" in message
        assert "poller=on" in message
    finally:
        service.shutdown()


def _owner_in_child(service: DataRefreshJobService) -> tuple[int, str]:
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the forked child
        status = 0
        try:
            service.start_dispatcher()
            os.write(write_end, service._owner.encode())
        except BaseException:
            status = 1
        finally:
            os._exit(status)
    os.close(write_end)
    with os.fdopen(read_end, "rb") as reader:
        owner = reader.read().decode()
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    return pid, owner


def test_start_dispatcher_gives_each_forked_process_its_own_lease_owner(
    job_engine,
):
    service = DataRefreshJobService(
        job_engine,
        executor=SynchronousExecutor(),
        handlers={"update_database": adapt_zero_arg_handler(lambda: True)},
        dispatch_on_startup=False,
        start_poller=False,
        defer_start=True,
    )
    master_owner = service._owner

    first_pid, first_owner = _owner_in_child(service)
    second_pid, second_owner = _owner_in_child(service)

    assert len({master_owner, first_owner, second_owner}) == 3
    assert f":{first_pid}:" in first_owner
    assert f":{second_pid}:" in second_owner
    service.shutdown()


def test_dispatcher_started_before_fork_refuses_to_run_in_the_child(job_engine):
    service = DataRefreshJobService(
        job_engine,
        executor=SynchronousExecutor(),
        handlers={"update_database": adapt_zero_arg_handler(lambda: True)},
        dispatch_on_startup=False,
        start_poller=False,
    )
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the forked child
        message = b""
        try:
            service.start_dispatcher()
        except RuntimeError as error:
            message = str(error).encode()
        finally:
            os.write(write_end, message)
            os._exit(0)
    os.close(write_end)
    with os.fdopen(read_end, "rb") as reader:
        message = reader.read().decode()
    os.waitpid(pid, 0)
    assert "defer_start" in message
    service.shutdown()


def test_builder_defers_dispatch_when_the_server_requests_it(monkeypatch):
    from types import SimpleNamespace

    import app.services.job_service as job_service_module

    captured = {}

    def fake_service(*args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(job_service_module, "DataRefreshJobService", fake_service)
    monkeypatch.setattr(job_service_module, "build_default_refresh_handlers", lambda *a, **k: {})
    settings = SimpleNamespace(environment="production", data_refresh_poller_enabled=True)

    monkeypatch.delenv(job_service_module.DEFER_DISPATCHER_ENV, raising=False)
    job_service_module.build_data_refresh_job_service(None, settings, player_service=None)
    assert captured["defer_start"] is False

    monkeypatch.setenv(job_service_module.DEFER_DISPATCHER_ENV, "1")
    job_service_module.build_data_refresh_job_service(None, settings, player_service=None)
    assert captured["defer_start"] is True


def test_the_poller_setting_turns_off_only_the_recovery_poller(monkeypatch):
    import app.services.job_service as job_service_module
    from app.config.settings import load_settings

    captured = {}

    def fake_service(*args, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(job_service_module, "DataRefreshJobService", fake_service)
    monkeypatch.setattr(job_service_module, "build_default_refresh_handlers", lambda *a, **k: {})

    default = load_settings(environ={"FLASK_ENV": "development"})
    job_service_module.build_data_refresh_job_service(None, default, player_service=None)
    assert (captured["start_poller"], captured["dispatch_on_startup"]) == (True, True)

    off = load_settings(environ={"FLASK_ENV": "development", "DATA_REFRESH_POLLER_ENABLED": "false"})
    job_service_module.build_data_refresh_job_service(None, off, player_service=None)
    assert (captured["start_poller"], captured["dispatch_on_startup"]) == (False, True)
