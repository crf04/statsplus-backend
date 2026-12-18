"""Migration 092: the tracking feeds' other values on ``player_game_tracking`` (crf04/statsplus#564)."""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine, inspect, text

from app.migrations import run_migrations

pytestmark = pytest.mark.real_migrations

NEW_COLUMNS = (
    "touches",
    "passes_made",
    "passes_received",
    "secondary_ast",
    "ft_ast",
    "ast_pts_created",
    "contested_fgm",
    "contested_fga",
    "uncontested_fgm",
    "uncontested_fga",
    "rim_dfgm",
    "rim_dfga",
    "dist_miles",
    "avg_speed",
)


def test_092_adds_null_columns_to_stored_rows_and_reruns_as_a_noop(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    run_migrations(engine)
    with engine.begin() as connection:
        for name in NEW_COLUMNS:
            connection.execute(text(f"ALTER TABLE player_game_tracking DROP COLUMN {name}"))
        connection.execute(
            text(
                "INSERT INTO player_game_tracking (game_id, player_id, season, game_date, reb_chances,"
                " oreb_chances, dreb_chances, potential_ast, fetched_at) VALUES"
                " ('0022501192', 1642266, '2025-26', '2026-04-12', 2, 0, 2, 2, '2026-04-13 10:00:00')"
            )
        )
        connection.execute(text("DELETE FROM schema_migrations WHERE version = 92"))

    first = run_migrations(engine)
    second = run_migrations(engine)

    assert (first.applied, second.applied) == (("092_player_tracking_fields",), ())
    columns = {column["name"]: column for column in inspect(engine).get_columns("player_game_tracking")}
    assert all(columns[name]["nullable"] for name in NEW_COLUMNS)
    assert {str(columns[name]["type"]) for name in ("dist_miles", "avg_speed")} == {"FLOAT"}
    with engine.connect() as connection:
        assert connection.execute(
            text(f"SELECT reb_chances, potential_ast, {', '.join(NEW_COLUMNS)} FROM player_game_tracking")
        ).all() == [(2, 2, *(None,) * len(NEW_COLUMNS))]
