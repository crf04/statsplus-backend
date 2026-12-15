"""Advanced Game Logs values come from the same game as the published box score."""

import json
from dataclasses import replace

from app.services.canonical_game_ledger import canonical_row_checksum
from app.services.database_first_activation import decode_player_game_logs
from app.services.ledger_materialization import player_game_log_rows
from tests.services.test_ledger_derivations import _league_games


def test_pbp_metrics_follow_the_player_and_suppress_only_inconsistent_splits():
    game = _league_games()[0]
    evidence = {
        1001: {
            "ShotQualityAvg": 0.529,
            "AssistPoints": 12,
            "TwoPtAssists": 3,
            "ThreePtAssists": 2,
            "PtsUnassisted2s": 6,
            "PtsAssisted2s": 2,
            "PtsUnassisted3s": 3,
            "TwoPtShootingFoulsDrawn": 2,
            "ThreePtShootingFoulsDrawn": 1,
        },
        # A correction shifted a two-point make and an assist. The original
        # breakdowns no longer describe the corrected box score.
        1030: {
            "AssistPoints": 12,
            "TwoPtAssists": 3,
            "ThreePtAssists": 2,
            "PtsUnassisted2s": 6,
            "PtsAssisted3s": 3,
        },
    }
    archived = []
    for row in game.raw_rows:
        payload = {**row.payload, **evidence.get(row.entity_id, {})}
        archived.append(
            replace(
                row,
                payload=payload,
                observed_fields=tuple(sorted(payload)),
                checksum=canonical_row_checksum(payload),
            )
        )
    game = replace(game, raw_rows=tuple(archived), player_facts=game.player_facts[::-1]).with_checksum()
    payload = json.loads(json.dumps(list(player_game_log_rows(game)), default=str))
    rows = {r.player_id: r for r in decode_player_game_logs(payload)}
    assert rows[1001].pbp_shot_quality == 0.529
    assert rows[1001].pbp_ast_points == 12
    assert rows[1001].pbp_unassisted_fgm == 4
    assert rows[1001].pbp_shooting_fouls_drawn == 3
    assert rows[1030].pbp_shot_quality is None
    assert rows[1030].pbp_ast_points is None
    assert rows[1030].pbp_unassisted_fgm is None
    assert rows[1030].pbp_shooting_fouls_drawn == 0

    # No player carries shooting foul evidence in the original archive.
    original = list(player_game_log_rows(_league_games()[0]))
    assert all(row.get("pbp_shooting_fouls_drawn") is None for row in original)

    fallback = tuple(
        replace(row, payload={**row.payload, "LedgerEvidenceProvider": "nba_live_data"})
        if row.row_type == "team"
        else row
        for row in archived
    )
    for raw in ((), fallback):
        rows = list(player_game_log_rows(replace(game, raw_rows=raw)))
        assert len(rows) == 2
        assert not any(key.startswith("pbp_") for row in rows for key in row)


def test_shot_quality_is_published_only_for_a_player_with_a_shot_attempt():
    game = _league_games()[0]
    facts = tuple(
        replace(fact, field_goals_attempted=0) if fact.player_id == 1001 else fact
        for fact in game.player_facts
    )
    archived = tuple(
        replace(row, payload={**row.payload, "ShotQualityAvg": 0.5}) if row.entity_id in (1001, 1030) else row
        for row in game.raw_rows
    )
    rows = {
        row["player_id"]: row
        for row in player_game_log_rows(replace(game, player_facts=facts, raw_rows=archived))
    }
    assert "pbp_shot_quality" not in rows[1001]
    assert rows[1030]["pbp_shot_quality"] == 0.5
