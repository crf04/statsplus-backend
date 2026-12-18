"""Temporary-database tests for durable injury evidence snapshots."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine, event, func, select

from app.migrations import run_migrations
from app.models.injury_snapshot import InjurySourceSnapshot
from app.services.injury_snapshot_repository import (
    InjurySnapshotRepository,
    InjurySnapshotScope,
)
from tests.support.injury_reports import injury_reports, store_reports

NOW = datetime(2026, 1, 15, 23, 55, tzinfo=UTC)


def test_snapshot_replaces_raw_and_normalized_evidence_atomically(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'injuries.sqlite3'}")
    run_migrations(engine)
    repository = InjurySnapshotRepository(engine)
    scope = InjurySnapshotScope("2025-26", "0022500584")

    repository.publish(
        scope,
        source="nba_official",
        raw_payload=[{"ID": "6504", "status": "Questionable"}],
        source_entries=[{"entry_id": "nba_official:6504", "raw_status": "Questionable"}],
        normalized_entries=[
            {
                "entry_id": "nba_official:6504",
                "canonical_player_id": 2544,
                "canonical_status": "Questionable",
            }
        ],
        retrieved_at=NOW,
        unresolved_team_entry_count=0,
    )
    repository.publish(
        scope,
        source="nba_official",
        raw_payload=[{"ID": "6504", "status": "Out"}],
        source_entries=[{"entry_id": "nba_official:6504", "raw_status": "Out"}],
        normalized_entries=[
            {
                "entry_id": "nba_official:6504",
                "canonical_player_id": 2544,
                "canonical_status": "Out",
            }
        ],
        retrieved_at=NOW,
        unresolved_team_entry_count=0,
    )

    stored = repository.get(scope)
    assert stored is not None
    assert stored.normalized_entries == (
        {
            "entry_id": "nba_official:6504",
            "canonical_player_id": 2544,
            "canonical_status": "Out",
        },
    )
    assert stored.retrieved_at == NOW
    evidence = repository.get_evidence(scope)
    assert evidence is not None
    assert evidence.raw_payload == [{"ID": "6504", "status": "Out"}]
    assert evidence.source_entries == ({"entry_id": "nba_official:6504", "raw_status": "Out"},)


def test_one_league_feed_is_reused_without_copying_raw_payload_per_game(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'shared-injuries.sqlite3'}")
    run_migrations(engine)
    repository = InjurySnapshotRepository(engine)
    first = InjurySnapshotScope("2025-26", "0022500584")
    second = InjurySnapshotScope("2025-26", "0022500585")

    source = repository.publish(
        first,
        source="nba_official",
        raw_payload=[{"ID": "6504", "status": "Out"}],
        source_entries=[{"entry_id": "nba_official:6504", "raw_status": "Out"}],
        normalized_entries=[{"entry_id": "nba_official:6504", "team_id": 1}],
        retrieved_at=NOW,
        unresolved_team_entry_count=0,
    )
    repository.replace_from_source(
        second,
        source_snapshot=source,
        normalized_entries=[],
        unresolved_team_entry_count=0,
    )

    assert repository.get_evidence(first).raw_payload == [{"ID": "6504", "status": "Out"}]
    assert repository.get_evidence(second).raw_payload == [{"ID": "6504", "status": "Out"}]
    assert repository.get_latest_source("nba_official") == source
    with engine.connect() as connection:
        assert (
            connection.execute(select(func.count()).select_from(InjurySourceSnapshot.__table__)).scalar_one()
            == 1
        )


def test_game_snapshot_read_does_not_load_league_source_evidence(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'hot-path.sqlite3'}")
    run_migrations(engine)
    repository = InjurySnapshotRepository(engine)
    scope = InjurySnapshotScope("2025-26", "0022500584")
    repository.publish(
        scope,
        source="nba_official",
        raw_payload=[{"large": "league payload"}],
        source_entries=[{"entry_id": "nba_official:6504"}],
        normalized_entries=[{"entry_id": "nba_official:6504", "team_id": 1}],
        retrieved_at=NOW,
        unresolved_team_entry_count=2,
    )
    statements = []

    def record_statement(connection, cursor, statement, parameters, context, many):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        stored = repository.get(scope)
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)

    assert stored.normalized_entries == ({"entry_id": "nba_official:6504", "team_id": 1},)
    assert stored.unresolved_team_entry_count == 2
    assert len(statements) == 1
    assert "injury_source_snapshots" not in statements[0]
    assert "raw_payload" not in statements[0]


def test_get_many_reads_every_scope_with_one_statement(tmp_path):
    """The Slate asks this once per event on the page.  ``get`` called once
    per event pays one connection checkout and ``SELECT`` per event; the
    batched read composes the same identity ``WHERE`` clause once for every
    scope named, so N events cost one statement rather than N.
    """

    engine = create_engine(f"sqlite:///{tmp_path / 'batched-injuries.sqlite3'}")
    run_migrations(engine)
    repository = InjurySnapshotRepository(engine)
    scopes = [InjurySnapshotScope("2025-26", f"002250000{i}") for i in range(1, 4)]
    # Only the first two scopes have anything stored; the third has never
    # been observed, which ``get`` reports as ``None`` and ``get_many`` must
    # simply omit rather than raise for.
    for i, scope in enumerate(scopes[:2]):
        repository.publish(
            scope,
            source="nba_official",
            raw_payload=[{"ID": str(i)}],
            source_entries=[{"entry_id": f"nba_official:{i}"}],
            normalized_entries=[
                {
                    "entry_id": f"nba_official:{i}",
                    "team_id": 1,
                    "canonical_player_id": i,
                    "canonical_status": "Out",
                }
            ],
            retrieved_at=NOW,
            unresolved_team_entry_count=0,
        )

    statements = []

    def record_statement(connection, cursor, statement, parameters, context, many):
        if "injury_snapshots" in statement and "injury_source_snapshots" not in statement:
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        results = repository.get_many(scopes)
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)

    assert len(statements) == 1
    assert set(results) == {scopes[0], scopes[1]}
    assert results[scopes[0]].normalized_entries[0]["canonical_player_id"] == 0
    assert results[scopes[1]].normalized_entries[0]["canonical_player_id"] == 1
    # Matches what three individual ``get`` calls would have reported.
    assert results[scopes[0]] == repository.get(scopes[0])
    assert results[scopes[1]] == repository.get(scopes[1])
    assert repository.get(scopes[2]) is None


def test_source_retention_prunes_only_old_unreferenced_evidence(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'retention.sqlite3'}")
    run_migrations(engine)
    repository = InjurySnapshotRepository(engine)
    retained_scope = InjurySnapshotScope("2025-26", "retained")
    rotating_scope = InjurySnapshotScope("2025-26", "rotating")
    retained = repository.publish(
        retained_scope,
        source="nba_official",
        raw_payload=[{"version": "retained"}],
        source_entries=[],
        normalized_entries=[],
        retrieved_at=NOW,
        unresolved_team_entry_count=0,
    )

    for version in range(15):
        repository.publish(
            rotating_scope,
            source="nba_official",
            raw_payload=[{"version": version}],
            source_entries=[],
            normalized_entries=[],
            # The last report comes 121 hours on, so every earlier one is out of the history window.
            retrieved_at=NOW + timedelta(hours=121) if version == 14 else NOW,
            unresolved_team_entry_count=0,
        )

    with engine.connect() as connection:
        source_ids = (
            connection.execute(select(InjurySourceSnapshot.id).order_by(InjurySourceSnapshot.id))
            .scalars()
            .all()
        )
    assert retained.source_snapshot_id in source_ids
    assert len(source_ids) == 14
    assert repository.get_evidence(retained_scope).raw_payload == [{"version": "retained"}]
    assert repository.get_evidence(rotating_scope).raw_payload == [{"version": 14}]


def test_source_retention_keeps_every_report_seen_in_the_last_120_hours(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'history.sqlite3'}")
    run_migrations(engine)
    repository = InjurySnapshotRepository(engine)
    scope = InjurySnapshotScope("2025-26", "rotating")

    for version in range(20):
        repository.publish(
            scope,
            source="nba_official",
            raw_payload=[{"version": version}],
            source_entries=[{"version": version}],
            normalized_entries=[],
            retrieved_at=NOW + timedelta(hours=6 * version),
            unresolved_team_entry_count=0,
        )

    # The newest is seen at NOW + 114h: all 20 fall inside 120 hours.
    kept = repository.sources_seen_since("nba_official", NOW)
    assert [entries for _id, entries in kept] == [({"version": version},) for version in range(20)]
    assert [
        entries for _id, entries in repository.sources_seen_since("nba_official", NOW + timedelta(hours=108))
    ] == [
        ({"version": 18},),
        ({"version": 19},),
    ]


def test_stored_scopes_names_only_the_games_that_hold_a_snapshot(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'injuries.sqlite3'}")
    run_migrations(engine)
    repository = InjurySnapshotRepository(engine)
    held = InjurySnapshotScope("2025-26", "0022500584")
    other_season = InjurySnapshotScope("2024-25", "0022500585")
    free = InjurySnapshotScope("2025-26", "0022500585")
    repository.publish(
        held,
        source="nba_official",
        raw_payload=[],
        source_entries=[],
        normalized_entries=[],
        retrieved_at=NOW,
        unresolved_team_entry_count=0,
    )

    assert repository.stored_scopes((held, other_season, free)) == {held}
    assert repository.stored_scopes(()) == set()


def test_season_mentions_reads_only_the_seasons_reports_that_list_an_exact_id(tmp_path):
    repository = injury_reports(tmp_path)
    store_reports(repository, "2026-27", {"listed": "2026-10-21"}, (1627742, "LAC"), (201, "LAC"))
    store_reports(repository, "2026-27", {"longer-ids": "2026-10-22"}, (16277420, "LAC"), (21627742, "BOS"))
    store_reports(repository, "2026-27", {"other-player": "2026-10-23"}, (2011, "LAC"))
    store_reports(repository, "2025-26", {"last-season": "2025-10-21"}, (1627742, "LAC"))

    found = repository.get_season_mentions("2026-27", [1627742, 201])

    assert [scope.game_id for scope in found] == ["listed"]
    assert repository.get_season_mentions("2026-27", []) == {}
