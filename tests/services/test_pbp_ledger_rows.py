"""Advanced Game Logs values come from the same game as the published box score."""

import json
from dataclasses import replace

import pytest

from app.services.canonical_game_ledger import canonical_row_checksum
from app.services.database_first_activation import PublicationPayloadError, decode_player_game_logs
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


def test_full_game_counts_and_distances_round_trip_without_double_counting_turnovers():
    game = _league_games()[0]
    evidence = {
        "PtsPutbacks": 2,
        "SecondChancePoints": 4,
        "PenaltyPoints": 5,
        "Avg2ptShotDistance": 6.25,
        "Avg3ptShotDistance": 24.3,
        "SelfOReb": 1,
        "LiveBallTurnovers": 3,
        "DeadBallTurnovers": 4,
        "BadPassTurnovers": 1,
        "BadPassOutOfBoundsTurnovers": 1,
        "LostBallTurnovers": 2,
        "LostBallOutOfBoundsTurnovers": 1,
        "Turnovers": 7,
        "TwoPtShootingFoulsDrawn": 3,
        "ThreePtShootingFoulsDrawn": 1,
        "2pt And 1 Free Throw Trips": 1,
        "3pt And 1 Free Throw Trips": 1,
        "BadPassSteals": 1,
        "LostBallSteals": 2,
        "Steals": 3,
        "Blocks": 2,
        "RecoveredBlocks": 1,
    }
    raw = tuple(
        replace(r, payload={**r.payload, **evidence}) if r.entity_id == 1001 else r for r in game.raw_rows
    )
    facts = tuple(
        replace(p, turnovers=7, steals=3, blocks=2) if p.player_id == 1001 else p for p in game.player_facts
    )
    payload = json.loads(
        json.dumps(list(player_game_log_rows(replace(game, raw_rows=raw, player_facts=facts))), default=str)
    )
    rows = {r.player_id: r for r in decode_player_game_logs(payload)}
    r = rows[1001]
    assert (r.pbp_putback_pts, r.pbp_second_chance_pts, r.pbp_penalty_pts, r.pbp_self_oreb) == (2, 4, 5, 1)
    assert (r.pbp_avg_2pt_distance, r.pbp_avg_3pt_distance) == (6.25, 24.3)
    assert (r.pbp_live_tov, r.pbp_dead_tov, r.pbp_bad_pass_tov, r.pbp_lost_ball_tov) == (3, 4, 2, 3)
    assert (r.pbp_2pt_fouls_drawn, r.pbp_3pt_fouls_drawn, r.pbp_and_one_trips) == (3, 1, 2)
    assert (r.pbp_bad_pass_stl, r.pbp_lost_ball_stl, r.pbp_recovered_blk) == (1, 2, 1)
    assert rows[1030].pbp_2pt_fouls_drawn == 0
    assert rows[1030].pbp_putback_pts == 0
    assert rows[1030].pbp_avg_2pt_distance is None
    assert rows[1030].pbp_live_tov is None
    assert rows[1030].pbp_bad_pass_stl is None


def test_invalid_and_corrected_metrics_are_omitted_independently():
    game = _league_games()[0]
    evidence = {
        "LedgerProviderFG2A": 7,
        "Avg2ptShotDistance": 6.2,
        "Avg3ptShotDistance": float("inf"),
        "PtsPutbacks": False,
        "PenaltyPoints": 12,
        "SecondChancePoints": 3,
        "SelfOReb": 2,
        "RecoveredBlocks": 1,
        "BadPassSteals": 2,
        "LiveBallTurnovers": 2,
        "2pt And 1 Free Throw Trips": 5,
        "TwoPtShootingFoulsDrawn": 1,
    }
    raw = tuple(replace(r, payload={**r.payload, **evidence}) for r in game.raw_rows)
    row = next(r for r in player_game_log_rows(replace(game, raw_rows=raw)) if r["player_id"] == 1001)
    assert row["pbp_second_chance_pts"] == 3
    for key in (
        "avg_2pt_distance",
        "avg_3pt_distance",
        "putback_pts",
        "penalty_pts",
        "self_oreb",
        "recovered_blk",
        "bad_pass_stl",
        "live_tov",
        "and_one_trips",
    ):
        assert "pbp_" + key not in row


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("pbp_and_one_trips", 6),
        ("pbp_penalty_pts", 2.4),
        ("pbp_avg_2pt_distance", -1),
        ("pbp_avg_3pt_distance", float("nan")),
    ],
)
def test_invalid_publication_values_fail_decoding(field, value):
    payload = json.loads(json.dumps(list(player_game_log_rows(_league_games()[0])), default=str))
    row = next(r for r in payload if r["player_id"] == 1001)
    row[field] = value
    with pytest.raises(PublicationPayloadError, match=field):
        decode_player_game_logs(payload)


def test_box_score_corrections_suppress_only_the_affected_context():
    game = _league_games()[0]
    evidence = {
        "LedgerProviderPoints": 13,
        "LedgerProviderFG2M": 5,
        "LedgerProviderBlocks": 1,
        "PtsPutbacks": 2,
        "PenaltyPoints": 3,
        "SecondChancePoints": 4,
        "2pt And 1 Free Throw Trips": 1,
        "TwoPtShootingFoulsDrawn": 1,
        "BadPassSteals": 1,
        "DeadBallTurnovers": 1,
    }
    raw = tuple(replace(r, payload={**r.payload, **evidence}) for r in game.raw_rows)
    row = next(r for r in player_game_log_rows(replace(game, raw_rows=raw)) if r["player_id"] == 1001)
    for key in ("putback_pts", "penalty_pts", "second_chance_pts", "and_one_trips", "recovered_blk"):
        assert "pbp_" + key not in row
    assert row["pbp_bad_pass_stl"] == 1
    assert row["pbp_lost_ball_stl"] == 0
    assert row["pbp_dead_tov"] == 1
    assert row["pbp_live_tov"] == row["pbp_bad_pass_tov"] == row["pbp_lost_ball_tov"] == 0


def test_inconsistent_causes_and_corrected_threes_keep_only_supported_splits():
    game = _league_games()[0]
    evidence = {
        "LedgerProviderFG3M": 2,
        "TwoPtShootingFoulsDrawn": 1,
        "2pt And 1 Free Throw Trips": 1,
        "LiveBallTurnovers": 1,
    }
    raw = tuple(replace(r, payload={**r.payload, **evidence}) for r in game.raw_rows)
    row = next(r for r in player_game_log_rows(replace(game, raw_rows=raw)) if r["player_id"] == 1001)
    assert row["pbp_live_tov"] == 1
    assert row["pbp_shooting_fouls_drawn"] == 1
    assert "pbp_bad_pass_tov" not in row
    assert "pbp_lost_ball_tov" not in row
    assert "pbp_and_one_trips" not in row
