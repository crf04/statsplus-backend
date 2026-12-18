"""Day-scoped Target resolution, at the service and HTTP seams (#245).

Resolution composes the Slate the slate route serves and the Matchup document
the matchup route serves, so the service tests drive fake Slate and Matchup
seams around a real migrated SQLite database holding the caller's Targets.
The route tests stay at the HTTP seam with a stub service, matching
``test_targets``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine

import tests.services.test_matchup_service as matchup_doubles
from app.config.settings import NBASeasonSettings, RuntimeSettings
from app.domain.target_statistics import TARGET_STAT_KEYS
from app.errors import InvalidInputError, ProviderUnavailableError
from app.migrations import run_migrations
from app.models.user import User
from app.services.matchup import MatchupService
from app.services.matchup_injuries import (
    MatchupInjuryService,
    StoredMatchupInjuryReader,
    unavailable_injury_result,
)
from app.services.player_diet import (
    PlayerDietBaseline,
    PlayerDietResult,
    StoredPlayerDietFact,
    StoredPlayerDietObservation,
)
from app.services.player_game_log_repository import (
    PlayerGameLogReadFreshness,
    PlayerSeasonLogSummary,
    PlayerSeasonRate,
)
from app.services.player_pool import PlayerPool, PoolPlayer
from app.services.slate_service import SlateService
from app.services.stats_freshness_repository import StatsFreshness
from app.services.target_resolution import TargetResolutionService
from app.services.user_service import UserService
from tests.support.slate_catalog import NoNeighbourEvents

OWNER = "owner-uid"
GAME_ID = "0022500584"
LAL = 1610612747
OKC = 1610612760
MIA = 1610612748
DEN = 1610612743
SLATE_DATE = "2026-01-16"
TIP_OFF = "2026-01-17T00:30:00+00:00"

CORNER_THREE = {
    "base": "shot_zones",
    "slice_key": "Corner 3",
    "comparator": "at_or_above",
    "threshold": 0.4,
}
LOW_RIM = {
    "base": "shot_zones",
    "slice_key": "Restricted Area",
    "comparator": "at_or_below",
    "threshold": 0.25,
}
TRANSITION = {
    "base": "play_types",
    "slice_key": "Transition",
    "comparator": "at_or_above",
    "threshold": 0.2,
}

SHOT_ZONES = (
    "Restricted Area",
    "In The Paint (Non-RA)",
    "Mid-Range",
    "Corner 3",
    "Above the Break 3",
)


# --- fake seams ------------------------------------------------------------


#: The Slate's own reads, as its provenance block reports them.
SLATE_SOURCES = {
    "schedule": {"status": "fresh", "retrieved_at": None},
    "pool": {"status": None, "retrieved_at": None},
    "injuries": {"status": "unavailable", "retrieved_at": None},
}


class FakeSlate:
    """The date -> slate-events path both the slate and matchup reads use."""

    def __init__(self, games=None, *, error=None):
        self.games = [_game()] if games is None else games
        self.error = error
        self.calls = []

    def get_slate(self, requested_date=None):
        self.calls.append(requested_date)
        if self.error is not None:
            raise self.error
        return {
            "slate_date": requested_date or SLATE_DATE,
            "freshness": {"schedule": {"status": "fresh"}, "pool": {}},
            "games": list(self.games),
            "provenance": {"generation": [], "sources": dict(SLATE_SOURCES)},
        }


class FakeMatchups:
    def __init__(self, payloads=None):
        self.payloads = payloads or {GAME_ID: _matchup()}
        self.calls = []

    def get_matchup(self, *, game_id):
        self.calls.append(game_id)
        return self.payloads[game_id]


def _game(
    *,
    game_id=GAME_ID,
    away=(LAL, "LAL", "Los Angeles Lakers"),
    home=(OKC, "OKC", "Oklahoma City Thunder"),
):
    return {
        "game_id": game_id,
        "away_team": {
            "team_id": away[0],
            "tricode": away[1],
            "name": away[2],
            "targetable_player_count": 3,
        },
        "home_team": {
            "team_id": home[0],
            "tricode": home[1],
            "name": home[2],
            "targetable_player_count": 4,
        },
        "scheduled_at": TIP_OFF,
        "status": {"state": "scheduled", "label": "Scheduled"},
        "classification": None,
        "preseason": False,
    }


def _diet_fact(key, share, *, volume=100.0, games_played=20, average=0.2):
    return {
        "key": key,
        "season": {
            "share": share,
            "volume": volume,
            "games_played": games_played,
            "volume_unit": "field_goal_attempts",
            "league_average_share": average,
            "sigma_deviation": 1.0,
        },
    }


def _player(
    canonical_id,
    name,
    *,
    team_id=LAL,
    tricode="LAL",
    shot_zones=(),
    play_types=(),
    diet_thin=None,
    season_scoring=20.0,
    posted_markets=("PTS",),
    injury_badge_ref=None,
    player_source="player_pool",
    lines=None,
    line_prices=None,
):
    return {
        "canonical_id": canonical_id,
        "name": name,
        "team_id": team_id,
        "tricode": tricode,
        "player_source": player_source,
        "stat_categories": list(posted_markets),
        "focal_game_line": None,
        "posted_markets": list(posted_markets),
        "provenance": {},
        "lines": lines or {},
        "line_prices": line_prices or {},
        "season_scoring": season_scoring,
        "last_10_minutes": [],
        "diet_shares": {
            "play_types": list(play_types),
            "shot_zones": list(shot_zones),
            "shot_types": [],
            "assist_locations": [],
        },
        "diet_thin": {
            "play_types": False,
            "shot_zones": False,
            "shot_types": False,
            "assist_locations": False,
            **(diet_thin or {}),
        },
        "scores": {},
        "injury_badge_ref": injury_badge_ref,
    }


def _zone_diet(corner_three, restricted_area, **kwargs):
    """A complete five-slice shot-zone diet with the two shares under test."""

    remainder = round((1.0 - corner_three - restricted_area) / 3, 6)
    shares = {
        "Corner 3": corner_three,
        "Restricted Area": restricted_area,
        "In The Paint (Non-RA)": remainder,
        "Mid-Range": remainder,
        "Above the Break 3": remainder,
    }
    return tuple(_diet_fact(slice_key, shares[slice_key], **kwargs) for slice_key in SHOT_ZONES)


def _team_sheet(offset):
    return {
        "shot_zones": [
            row
            for slice_key in SHOT_ZONES
            for row in (
                {
                    "key": f"{slice_key}:FGA",
                    "label": f"{slice_key} FGA",
                    "markets": ["FGA", "FG3A"],
                    "season": {
                        "allowed_per_48": 20.0 + offset,
                        "percent_vs_league_average": offset * 5,
                        "sigma_deviation": offset / 2,
                        "rank": 4,
                    },
                    "last_15": {
                        "allowed_per_48": 22.0 + offset,
                        "percent_vs_league_average": offset * 6,
                        "sigma_deviation": offset / 3,
                        "rank": 2,
                    },
                },
                {
                    "key": f"{slice_key}:FGM",
                    "label": f"{slice_key} FGM",
                    "markets": ["PTS", "3PM", "PA", "PR", "PRA"],
                    "season": {
                        "allowed_per_48": 9.0 + offset,
                        "percent_vs_league_average": offset * 3,
                        "sigma_deviation": offset / 4,
                        "rank": 7,
                    },
                    "last_15": {
                        "allowed_per_48": 10.0 + offset,
                        "percent_vs_league_average": offset * 4,
                        "sigma_deviation": offset / 5,
                        "rank": 9,
                    },
                },
            )
        ],
        "play_types": [
            {
                "key": "Transition:PTS",
                "label": "Transition PTS",
                "markets": ["PTS", "PA", "PR", "PRA"],
                "season": {
                    "allowed_per_48": 16.0 + offset,
                    "percent_vs_league_average": offset * 2,
                    "sigma_deviation": offset,
                    "rank": 11,
                },
                "last_15": None,
            }
        ],
        "shot_types": [],
        "assist_locations": [],
        "traditional": [],
    }


def _league_sheet():
    return {
        "shot_zones": [
            row
            for slice_key in SHOT_ZONES
            for row in (
                {
                    "key": f"{slice_key}:FGA",
                    "season": {"average_allowed_per_48": 20.0, "sigma": 2.0},
                    "last_15": {"average_allowed_per_48": 22.0, "sigma": 2.5},
                },
                {
                    "key": f"{slice_key}:FGM",
                    "season": {"average_allowed_per_48": 9.0, "sigma": 1.0},
                    "last_15": {"average_allowed_per_48": 10.0, "sigma": 1.5},
                },
            )
        ],
        "play_types": [
            {
                "key": "Transition:PTS",
                "season": {"average_allowed_per_48": 16.0, "sigma": 2.0},
                "last_15": None,
            }
        ],
        "shot_types": [],
        "assist_locations": [],
        "traditional": [],
    }


def _availability():
    available = {"status": "available", "unavailable_reason": None}
    return {
        "shot_zones": {"season": dict(available), "last_15": dict(available)},
        "shot_types": {"season": dict(available), "last_15": dict(available)},
        "assist_locations": {"season": dict(available), "last_15": dict(available)},
        "traditional": {"season": dict(available), "last_15": dict(available)},
        "play_types": {
            "season": dict(available),
            "last_15": {
                "status": "unavailable",
                "unavailable_reason": "provider_window_unsupported",
            },
        },
    }


def _historical_availability():
    """A completed game: no Last-15 snapshot was ever captured for it."""

    states = _availability()
    for base in states:
        states[base]["last_15"] = {
            "status": "missing",
            "unavailable_reason": "not_stored",
        }
    return states


def _historical_sheet(offset):
    """The same sheet with every Last-15 window nulled by its availability."""

    sheet = _team_sheet(offset)
    for rows in sheet.values():
        for row in rows:
            row["last_15"] = None
    return sheet


def _matchup(
    *,
    players=None,
    participants=None,
    game=None,
    surface_availability=None,
    historical=False,
    team_sheet=None,
):
    if players is None:
        players = [
            _player(1, "Corner Sniper", shot_zones=_zone_diet(0.4, 0.2)),
            _player(2, "Rim Runner", shot_zones=_zone_diet(0.1, 0.5), season_scoring=9.0),
        ]
    resolved_game = game or _game()
    sheet = team_sheet or _team_sheet
    return {
        "game": resolved_game,
        "experience": {
            "mode": "historical" if historical else "current",
            "player_source": "game_logs" if historical else "player_pool",
            "sections": {
                "participants": participants
                or (
                    {
                        "status": "available",
                        "source": "player_game_logs",
                        "context": "completed_season",
                        "unavailable_reason": None,
                    }
                    if historical
                    else {
                        "status": "available",
                        "source": "player_pool",
                        "context": "posted_markets",
                        "unavailable_reason": None,
                    }
                )
            },
        },
        "league": {
            "surface_availability": surface_availability or _availability(),
            "defense_sheet": _league_sheet(),
            "defensive_columns": {},
        },
        "teams": [
            {
                "team_id": resolved_game["away_team"]["team_id"],
                "tricode": resolved_game["away_team"]["tricode"],
                "name": resolved_game["away_team"]["name"],
                "defense_sheet": sheet(1.0),
                "defensive_columns": {},
            },
            {
                "team_id": resolved_game["home_team"]["team_id"],
                "tricode": resolved_game["home_team"]["tricode"],
                "name": resolved_game["home_team"]["name"],
                "defense_sheet": sheet(-1.0),
                "defensive_columns": {},
            },
        ],
        "players": list(players),
        "injuries": {},
        # The Matchup's own non-Publication reads.
        "freshness": {
            "pool": {"status": "fresh", "retrieved_at": "2026-01-15T10:00:00+00:00"},
            "injuries": {"status": "unavailable", "retrieved_at": None},
        },
    }


# --- service ---------------------------------------------------------------


@pytest.fixture
def target_engine(tmp_path):
    """A migrated application database holding the resolving account."""

    engine = create_engine(f"sqlite:///{tmp_path / 'resolve.sqlite3'}")
    run_migrations(engine)
    with engine.begin() as connection:
        connection.execute(
            User.__table__.insert(),
            {
                "firebase_uid": OWNER,
                "email": f"{OWNER}@example.com",
                "display_name": OWNER,
                "photo_url": None,
                "created_at": datetime(2026, 8, 1, tzinfo=UTC),
                "last_login": datetime(2026, 8, 1, tzinfo=UTC),
                "is_active": True,
            },
        )
    yield engine
    engine.dispose()


@pytest.fixture
def targets(target_engine, runtime_settings):
    return UserService(target_engine, settings=runtime_settings)


@pytest.fixture
def resolve(targets):
    """Build the resolver over the caller's real Targets and fake seams."""

    def _resolve(*, slate=None, matchups=None, date=SLATE_DATE):
        service = TargetResolutionService(
            targets=targets,
            slates=slate or FakeSlate(),
            matchups=matchups or FakeMatchups(),
        )
        return service.resolve(OWNER, requested_date=date)

    return _resolve


def _create(targets, *, opponent="OKC", qualifiers=(CORNER_THREE,), note=None):
    return targets.create_target(OWNER, opponent=opponent, qualifiers=list(qualifiers), note=note)


def test_a_live_target_lists_the_opposing_pool_members_meeting_the_qualifier(targets, resolve):
    created = _create(targets)

    payload = resolve()

    assert payload["slate_date"] == SLATE_DATE
    assert len(payload["targets"]) == 1
    resolved = payload["targets"][0]
    assert resolved["target"] == created
    thunder = {
        "team_id": OKC,
        "tricode": "OKC",
        "name": "Oklahoma City Thunder",
    }
    lakers = {
        "team_id": LAL,
        "tricode": "LAL",
        "name": "Los Angeles Lakers",
    }
    assert resolved["game"] == {
        "game_id": GAME_ID,
        "scheduled_at": TIP_OFF,
        "status": {"state": "scheduled", "label": "Scheduled"},
        "opponent": thunder,
        "opposing_team": lakers,
        "away": lakers,
        "home": thunder,
    }
    # The Slate prints "AWAY @ HOME"; this opponent is at home, so the two
    # namings cross.
    assert resolved["game"]["away"]["tricode"] == "LAL"
    assert resolved["game"]["home"]["tricode"] == "OKC"
    assert resolved["game"]["home"] == resolved["game"]["opponent"]
    assert resolved["game"]["away"] == resolved["game"]["opposing_team"]
    assert [player["name"] for player in resolved["players"]] == ["Corner Sniper"]
    assert resolved["players"][0] == {
        "canonical_id": 1,
        "name": "Corner Sniper",
        "team_id": LAL,
        "tricode": "LAL",
        "position": None,
        "posted_markets": ["PTS"],
        "injury_badge_ref": None,
        "season_scoring": 20.0,
        # This resolver has no season-log reader, so no stat has a value.
        "season_averages": dict.fromkeys(sorted(TARGET_STAT_KEYS)),
        # No line is posted and there is no season log to read games from.
        "lines": {},
        "line_prices": {},
        "last_five_games": [],
        "thin": False,
        "shares": [
            {
                "base": "shot_zones",
                "slice_key": "Corner 3",
                "share": 0.4,
                "league_average_share": 0.2,
            }
        ],
    }


def test_the_opponents_own_players_are_never_listed(targets, resolve):
    _create(targets)
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(
                        3,
                        "Thunder Sniper",
                        team_id=OKC,
                        tricode="OKC",
                        shot_zones=_zone_diet(0.45, 0.2),
                    ),
                    _player(1, "Corner Sniper", shot_zones=_zone_diet(0.4, 0.2)),
                ]
            )
        }
    )

    payload = resolve(matchups=matchups)

    assert [player["name"] for player in payload["targets"][0]["players"]] == ["Corner Sniper"]


@pytest.mark.parametrize(
    ("comparator", "threshold", "share", "expected"),
    [
        ("at_or_above", 0.4, 0.4, True),
        ("at_or_above", 0.4, 0.39, False),
        ("at_or_above", 0.4, 0.41, True),
        ("at_or_below", 0.25, 0.25, True),
        ("at_or_below", 0.25, 0.26, False),
        ("at_or_below", 0.25, 0.24, True),
    ],
)
def test_both_comparators_are_inclusive(targets, resolve, comparator, threshold, share, expected):
    _create(
        targets,
        qualifiers=[
            {
                "base": "shot_zones",
                "slice_key": "Corner 3",
                "comparator": comparator,
                "threshold": threshold,
            }
        ],
    )
    matchups = FakeMatchups(
        {GAME_ID: _matchup(players=[_player(1, "Edge", shot_zones=_zone_diet(share, 0.2))])}
    )

    payload = resolve(matchups=matchups)

    named = [player["name"] for player in payload["targets"][0]["players"]]
    assert named == (["Edge"] if expected else [])


def test_two_qualifiers_return_only_players_meeting_both(targets, resolve):
    _create(targets, qualifiers=[CORNER_THREE, LOW_RIM])
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(1, "Both", shot_zones=_zone_diet(0.42, 0.2)),
                    _player(2, "Corner only", shot_zones=_zone_diet(0.42, 0.4)),
                    _player(3, "Rim only", shot_zones=_zone_diet(0.1, 0.2)),
                ]
            )
        }
    )

    payload = resolve(matchups=matchups)

    resolved = payload["targets"][0]
    assert [player["name"] for player in resolved["players"]] == ["Both"]
    assert [share["slice_key"] for share in resolved["players"][0]["shares"]] == [
        "Corner 3",
        "Restricted Area",
    ]


def test_a_qualifier_whose_slice_the_player_has_no_fact_for_never_matches(targets, resolve):
    _create(targets, qualifiers=[TRANSITION])
    matchups = FakeMatchups(
        {GAME_ID: _matchup(players=[_player(1, "No play types", shot_zones=_zone_diet(0.4, 0.2))])}
    )

    payload = resolve(matchups=matchups)

    assert payload["targets"][0]["players"] == []


def test_a_missing_fact_is_not_a_share_of_zero_for_an_at_or_below_qualifier(targets, resolve):
    """`≤ 20%` must not be satisfied by having no shot-zone diet at all."""

    _create(
        targets,
        qualifiers=[
            {
                "base": "shot_zones",
                "slice_key": "Restricted Area",
                "comparator": "at_or_below",
                "threshold": 0.2,
            }
        ],
    )
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(1, "No shot zones at all", shot_zones=()),
                    _player(
                        2,
                        "Genuinely rim-light",
                        shot_zones=_zone_diet(0.3, 0.15),
                        season_scoring=9.0,
                    ),
                ]
            )
        }
    )

    payload = resolve(matchups=matchups)

    assert [player["name"] for player in payload["targets"][0]["players"]] == ["Genuinely rim-light"]


def test_players_keep_the_matchups_own_ordering(targets, resolve):
    _create(targets, qualifiers=[LOW_RIM])
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(1, "Top", shot_zones=_zone_diet(0.3, 0.2), season_scoring=28.0),
                    _player(2, "Middle", shot_zones=_zone_diet(0.3, 0.2), season_scoring=17.0),
                    _player(3, "Bottom", shot_zones=_zone_diet(0.3, 0.2), season_scoring=4.0),
                ]
            )
        }
    )

    payload = resolve(matchups=matchups)

    assert [player["name"] for player in payload["targets"][0]["players"]] == [
        "Top",
        "Middle",
        "Bottom",
    ]


def test_posted_markets_and_the_injury_badge_come_from_the_matchup(targets, resolve):
    _create(targets)
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(
                        1,
                        "Corner Sniper",
                        shot_zones=_zone_diet(0.4, 0.2),
                        posted_markets=("PTS", "3PM"),
                        injury_badge_ref="nba_official:6504",
                    )
                ]
            )
        }
    )

    player = resolve(matchups=matchups)["targets"][0]["players"][0]

    assert player["posted_markets"] == ["PTS", "3PM"]
    assert player["injury_badge_ref"] == "nba_official:6504"


def test_a_thin_diet_is_flagged_rather_than_excluded(targets, resolve):
    """The Matchup's own verdict, carried through rather than recomputed."""

    _create(targets)
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(
                        1,
                        "Thin",
                        shot_zones=_zone_diet(0.4, 0.2),
                        diet_thin={"shot_zones": True},
                    ),
                    _player(
                        2,
                        "Solid",
                        shot_zones=_zone_diet(0.4, 0.2),
                        season_scoring=6.0,
                    ),
                ]
            )
        }
    )

    players = resolve(matchups=matchups)["targets"][0]["players"]

    assert [(player["name"], player["thin"]) for player in players] == [
        ("Thin", True),
        ("Solid", False),
    ]


def test_a_thin_base_makes_the_player_thin_whichever_qualifier_named_it(targets, resolve):
    """One thin Base is enough; a last-Qualifier-wins read would miss it."""

    _create(targets, qualifiers=[CORNER_THREE, TRANSITION])
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(
                        1,
                        "Thin zones, solid plays",
                        shot_zones=_zone_diet(0.4, 0.2),
                        play_types=(_diet_fact("Transition", 0.3),),
                        diet_thin={"shot_zones": True, "play_types": False},
                    ),
                    _player(
                        2,
                        "Solid zones, thin plays",
                        shot_zones=_zone_diet(0.4, 0.2),
                        play_types=(_diet_fact("Transition", 0.3),),
                        diet_thin={"shot_zones": False, "play_types": True},
                        season_scoring=9.0,
                    ),
                    _player(
                        3,
                        "Solid throughout",
                        shot_zones=_zone_diet(0.4, 0.2),
                        play_types=(_diet_fact("Transition", 0.3),),
                        season_scoring=6.0,
                    ),
                ]
            )
        }
    )

    players = resolve(matchups=matchups)["targets"][0]["players"]

    assert [(player["name"], player["thin"]) for player in players] == [
        ("Thin zones, solid plays", True),
        ("Solid zones, thin plays", True),
        ("Solid throughout", False),
    ]


def test_a_base_a_qualifier_never_names_cannot_make_a_player_thin(targets, resolve):
    _create(targets, qualifiers=[CORNER_THREE])
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(
                        1,
                        "Thin somewhere else",
                        shot_zones=_zone_diet(0.4, 0.2),
                        diet_thin={"play_types": True, "assist_locations": True},
                    )
                ]
            )
        }
    )

    assert resolve(matchups=matchups)["targets"][0]["players"][0]["thin"] is False


def test_the_context_repeats_the_matchup_defense_sheet_for_that_slice(targets, resolve):
    _create(targets, qualifiers=[CORNER_THREE, TRANSITION])
    matchups = FakeMatchups()

    resolved = resolve(matchups=matchups)["targets"][0]

    matchup = matchups.payloads[GAME_ID]
    opponent_sheet = next(team for team in matchup["teams"] if team["team_id"] == OKC)["defense_sheet"]
    league_sheet = matchup["league"]["defense_sheet"]
    corner, transition = resolved["context"]

    assert corner["base"] == "shot_zones"
    assert corner["slice_key"] == "Corner 3"
    assert corner["label"] == "Corner 3"
    assert corner["availability"] == {
        "season": {"status": "available", "unavailable_reason": None},
        "last_15": {"status": "available", "unavailable_reason": None},
    }
    assert [metric["key"] for metric in corner["metrics"]] == [
        "Corner 3:FGA",
        "Corner 3:FGM",
    ]
    expected_row = next(row for row in opponent_sheet["shot_zones"] if row["key"] == "Corner 3:FGA")
    expected_league = next(row for row in league_sheet["shot_zones"] if row["key"] == "Corner 3:FGA")
    assert corner["metrics"][0] == {
        "key": "Corner 3:FGA",
        "label": expected_row["label"],
        "markets": expected_row["markets"],
        "opponent": {
            "season": expected_row["season"],
            "last_15": expected_row["last_15"],
        },
        "league": {
            "season": expected_league["season"],
            "last_15": expected_league["last_15"],
        },
    }
    assert transition["label"] == "Transition"
    assert transition["availability"]["last_15"] == {
        "status": "unavailable",
        "unavailable_reason": "provider_window_unsupported",
    }
    assert transition["metrics"][0]["opponent"]["last_15"] is None


def test_an_idle_opponent_has_no_game_and_no_players(targets, resolve):
    created = _create(targets, opponent="MIA")

    resolved = resolve()["targets"][0]

    assert resolved == {
        "target": created,
        "game": None,
        "stat_columns": ["3PA", "3PA/36", "PTS", "PTS/36"],
        "context": [],
        "availability": {
            "status": "unavailable",
            "source": None,
            "context": None,
            "unavailable_reason": "opponent_idle",
        },
        "players": [],
    }


def test_live_targets_come_before_idle_targets(targets, resolve):
    idle = _create(targets, opponent="MIA")
    live = _create(targets, opponent="OKC")
    also_idle = _create(targets, opponent="DEN")

    payload = resolve()

    assert [item["target"]["id"] for item in payload["targets"]] == [
        live["id"],
        also_idle["id"],
        idle["id"],
    ]
    assert payload["targets"][0]["game"] is not None
    assert [item["game"] for item in payload["targets"][1:]] == [None, None]


def test_an_unavailable_pool_says_so_and_lists_no_players(targets, resolve):
    _create(targets)
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[],
                participants={
                    "status": "unavailable",
                    "source": "player_pool",
                    "context": None,
                    "unavailable_reason": "player_pool_unavailable",
                },
            )
        }
    )

    resolved = resolve(matchups=matchups)["targets"][0]

    assert resolved["availability"] == {
        "status": "unavailable",
        "source": "player_pool",
        "context": None,
        "unavailable_reason": "player_pool_unavailable",
    }
    assert resolved["players"] == []
    assert resolved["game"] is not None


def test_an_available_pool_with_no_qualifying_player_is_not_an_unavailable_pool(targets, resolve):
    _create(targets)
    matchups = FakeMatchups(
        {GAME_ID: _matchup(players=[_player(2, "Rim Runner", shot_zones=_zone_diet(0.1, 0.5))])}
    )

    resolved = resolve(matchups=matchups)["targets"][0]

    assert resolved["availability"]["status"] == "available"
    assert resolved["players"] == []


def test_a_completed_game_resolves_against_its_game_log_participants(targets, resolve):
    """The Matchup page lists participants for a completed game, so this does.

    A Target and the Matchup detail page must agree about the same game on the
    same date, whichever evidence named that game's players.
    """

    _create(targets)
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                historical=True,
                players=[
                    _player(
                        1,
                        "Played that night",
                        shot_zones=_zone_diet(0.42, 0.2),
                        player_source="game_logs",
                        posted_markets=(),
                    ),
                    _player(
                        2,
                        "Missed the cut",
                        shot_zones=_zone_diet(0.1, 0.5),
                        player_source="game_logs",
                        posted_markets=(),
                        season_scoring=8.0,
                    ),
                ],
            )
        }
    )

    resolved = resolve(matchups=matchups)["targets"][0]

    assert resolved["availability"] == {
        "status": "available",
        "source": "game_logs",
        "context": "completed_season",
        "unavailable_reason": None,
    }
    assert [player["name"] for player in resolved["players"]] == ["Played that night"]
    assert resolved["players"][0]["posted_markets"] == []
    assert resolved["players"][0]["shares"] == [
        {
            "base": "shot_zones",
            "slice_key": "Corner 3",
            "share": 0.42,
            "league_average_share": 0.2,
        }
    ]


def test_a_completed_games_context_reads_its_own_defense_windows(targets, resolve):
    """A completed game has no Last-15 snapshot; the Season window still reads."""

    _create(targets)
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                historical=True,
                surface_availability=_historical_availability(),
                team_sheet=_historical_sheet,
            )
        }
    )

    corner = resolve(matchups=matchups)["targets"][0]["context"][0]

    assert corner["availability"] == {
        "season": {"status": "available", "unavailable_reason": None},
        "last_15": {"status": "missing", "unavailable_reason": "not_stored"},
    }
    assert corner["metrics"][0]["opponent"]["season"] == {
        "allowed_per_48": 19.0,
        "percent_vs_league_average": -5.0,
        "sigma_deviation": -0.5,
        "rank": 4,
    }
    assert corner["metrics"][0]["opponent"]["last_15"] is None


def test_incomplete_game_logs_leave_a_completed_game_without_participants(targets, resolve):
    _create(targets)
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                historical=True,
                players=[],
                participants={
                    "status": "unavailable",
                    "source": "player_game_logs",
                    "context": None,
                    "unavailable_reason": "game_logs_incomplete",
                },
            )
        }
    )

    resolved = resolve(matchups=matchups)["targets"][0]

    assert resolved["players"] == []
    assert resolved["availability"] == {
        "status": "unavailable",
        "source": "game_logs",
        "context": None,
        "unavailable_reason": "game_logs_incomplete",
    }


def test_one_game_is_read_once_however_many_targets_name_that_opponent(targets, resolve):
    _create(targets, qualifiers=[CORNER_THREE])
    _create(targets, qualifiers=[LOW_RIM])
    matchups = FakeMatchups()

    payload = resolve(matchups=matchups)

    assert len(payload["targets"]) == 2
    assert matchups.calls == [GAME_ID]


def test_targets_on_both_sides_of_one_game_read_it_once_and_keep_their_sides(targets, resolve):
    okc = _create(targets, opponent="OKC", qualifiers=[CORNER_THREE])
    lal = _create(targets, opponent="LAL", qualifiers=[CORNER_THREE])
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(1, "Laker", shot_zones=_zone_diet(0.4, 0.2)),
                    _player(
                        2,
                        "Thunder",
                        team_id=OKC,
                        tricode="OKC",
                        shot_zones=_zone_diet(0.45, 0.2),
                        season_scoring=9.0,
                    ),
                ]
            )
        }
    )

    payload = resolve(matchups=matchups)

    assert matchups.calls == [GAME_ID]
    resolved = {item["target"]["id"]: item for item in payload["targets"]}
    assert resolved[okc["id"]]["game"]["opposing_team"]["tricode"] == "LAL"
    assert [p["name"] for p in resolved[okc["id"]]["players"]] == ["Laker"]
    assert resolved[lal["id"]]["game"]["opposing_team"]["tricode"] == "OKC"
    assert [p["name"] for p in resolved[lal["id"]]["players"]] == ["Thunder"]


def test_two_live_games_on_one_slate_each_resolve_from_their_own_matchup(targets, resolve):
    """A single-slot cache would hand the second Target the first game."""

    other_game_id = "0022500585"
    second = _game(
        game_id=other_game_id,
        away=(MIA, "MIA", "Miami Heat"),
        home=(DEN, "DEN", "Denver Nuggets"),
    )
    okc = _create(targets, opponent="OKC", qualifiers=[CORNER_THREE])
    den = _create(targets, opponent="DEN", qualifiers=[CORNER_THREE])
    slate = FakeSlate(games=[_game(), second])
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(players=[_player(1, "Laker", shot_zones=_zone_diet(0.4, 0.2))]),
            other_game_id: _matchup(
                game=second,
                players=[
                    _player(
                        2,
                        "Heater",
                        team_id=MIA,
                        tricode="MIA",
                        shot_zones=_zone_diet(0.44, 0.2),
                    )
                ],
            ),
        }
    )

    payload = resolve(slate=slate, matchups=matchups)

    assert sorted(matchups.calls) == sorted([GAME_ID, other_game_id])
    resolved = {item["target"]["id"]: item for item in payload["targets"]}
    assert resolved[okc["id"]]["game"]["game_id"] == GAME_ID
    assert [p["name"] for p in resolved[okc["id"]]["players"]] == ["Laker"]
    assert resolved[den["id"]]["game"]["game_id"] == other_game_id
    assert [p["name"] for p in resolved[den["id"]]["players"]] == ["Heater"]


def test_a_game_no_target_names_is_never_read(targets, resolve):
    _create(targets, opponent="MIA")
    matchups = FakeMatchups()

    resolve(matchups=matchups)

    assert matchups.calls == []


def test_an_account_without_targets_resolves_to_an_empty_list(resolve):
    matchups = FakeMatchups()

    payload = resolve(matchups=matchups)

    assert payload["targets"] == []
    assert matchups.calls == []


def test_the_requested_date_is_the_slates_own_date(targets, resolve):
    _create(targets)
    slate = FakeSlate()

    payload = resolve(slate=slate, date="2026-02-01")

    assert slate.calls == ["2026-02-01"]
    assert payload["slate_date"] == "2026-02-01"


class _NeighbourSlate(FakeSlate):
    """A Slate naming its next game date only when its neighbours are read."""

    def __init__(self, games_by_day, next_day):
        super().__init__([])
        self.games_by_day = games_by_day
        self.next_day = next_day

    def get_slate(self, requested_date=None, *, neighbours=True):
        day = requested_date or SLATE_DATE
        self.calls.append((day, neighbours))
        return {
            "slate_date": day,
            "freshness": {"schedule": {"status": "fresh"}, "pool": {}},
            "provenance": {"generation": [], "sources": dict(SLATE_SOURCES)},
            "games": self.games_by_day.get(day, []),
            "previous_game_date": None,
            "next_game_date": self.next_day if neighbours and day == SLATE_DATE else None,
        }


def test_a_day_with_games_never_reads_its_neighbouring_dates(targets, resolve):
    _create(targets)
    slate = _NeighbourSlate({SLATE_DATE: [_game()]}, next_day="2026-01-17")

    payload = resolve(slate=slate)

    assert slate.calls == [(SLATE_DATE, False)]
    assert [entry["game"]["game_id"] for entry in payload["targets"]] == [GAME_ID]


def test_next_game_day_from_a_day_without_games_resolves_the_next_slate(targets):
    _create(targets)
    slate = _NeighbourSlate({"2026-01-17": [_game()]}, next_day="2026-01-17")

    payload = TargetResolutionService(targets=targets, slates=slate, matchups=FakeMatchups()).resolve(
        OWNER, fallback="next_game_day"
    )

    assert payload["slate_date"] == "2026-01-17"
    assert [entry["game"]["game_id"] for entry in payload["targets"]] == [GAME_ID]


class _MidnightSlate(_NeighbourSlate):
    """A Slate whose current ET date turns over after its first read."""

    def __init__(self):
        super().__init__({"2026-01-17": [_game()]}, next_day="2026-01-17")
        self.today = iter([SLATE_DATE, "2026-01-17"])

    def get_slate(self, requested_date=None, *, neighbours=True):
        return super().get_slate(requested_date or next(self.today), neighbours=neighbours)


def test_a_day_without_games_answers_for_that_day_when_et_midnight_passes_mid_request(targets, resolve):
    _create(targets)
    slate = _MidnightSlate()

    payload = resolve(slate=slate, date=None)

    assert payload["slate_date"] == SLATE_DATE
    assert payload["targets"][0]["game"] is None
    assert slate.calls == [(SLATE_DATE, False), (SLATE_DATE, True)]


def test_a_malformed_date_is_refused_by_the_slates_own_rule(targets, resolve):
    _create(targets)
    slate = FakeSlate(error=InvalidInputError("The slate date must use YYYY-MM-DD."))

    with pytest.raises(InvalidInputError):
        resolve(slate=slate, date="16-01-2026")


def test_a_postponed_game_stays_live_and_keeps_its_slate_status(targets, resolve):
    _create(targets)
    game = _game()
    game["status"] = {"state": "postponed", "label": "PPD"}
    slate = FakeSlate(games=[game])
    matchups = FakeMatchups({GAME_ID: _matchup(game=game)})

    resolved = resolve(slate=slate, matchups=matchups)["targets"][0]

    assert resolved["game"]["status"] == {"state": "postponed", "label": "PPD"}


def test_an_opponent_playing_away_resolves_against_the_home_pool(targets, resolve):
    _create(targets, opponent="LAL")

    resolved = resolve()["targets"][0]

    assert resolved["game"]["opponent"]["tricode"] == "LAL"
    assert resolved["game"]["opposing_team"]["tricode"] == "OKC"
    # The same card, the same sides: only the Target's aim moved.
    assert resolved["game"]["away"]["tricode"] == "LAL"
    assert resolved["game"]["home"]["tricode"] == "OKC"
    assert resolved["game"]["away"] == resolved["game"]["opponent"]
    assert resolved["game"]["home"] == resolved["game"]["opposing_team"]
    assert resolved["players"] == []


# --- today: one draft against the current Slate Date -----------------------


#: An unsaved Target as ``UserService.validate_target_draft`` shapes it.
DRAFT = {
    "opponent": "OKC",
    "title": "OKC vs Corner 3 ≥ 40%",
    "note": None,
    "qualifiers": [CORNER_THREE],
}


@pytest.fixture
def today():
    """Ask whether one draft fires today, with no stored Targets to read."""

    def _today(draft=DRAFT, *, slate=None, matchups=None):
        service = TargetResolutionService(
            # A draft is stored nowhere, so there is no Target reader to ask.
            targets=SimpleNamespace(),
            slates=slate or FakeSlate(),
            matchups=matchups or FakeMatchups(),
        )
        return service.today(draft)

    return _today


def test_today_names_the_game_and_counts_the_fits_for_a_live_draft(targets, resolve, today):
    slate = FakeSlate()

    fired = today(slate=slate)

    # Today is the Slate's current date, never a requested one.
    assert slate.calls == [None]
    assert fired == {
        "game": {
            "game_id": GAME_ID,
            "scheduled_at": TIP_OFF,
            "status": {"state": "scheduled", "label": "Scheduled"},
            "opponent": {
                "team_id": OKC,
                "tricode": "OKC",
                "name": "Oklahoma City Thunder",
            },
            "opposing_team": {
                "team_id": LAL,
                "tricode": "LAL",
                "name": "Los Angeles Lakers",
            },
            "away": {
                "team_id": LAL,
                "tricode": "LAL",
                "name": "Los Angeles Lakers",
            },
            "home": {
                "team_id": OKC,
                "tricode": "OKC",
                "name": "Oklahoma City Thunder",
            },
        },
        "fit_count": 1,
    }
    # The same game and the same count a saved Target with these Qualifiers
    # resolves to.
    _create(targets)
    saved = resolve()["targets"][0]
    assert fired["game"] == saved["game"]
    assert fired["fit_count"] == len(saved["players"])


def test_today_is_none_for_an_idle_draft(today):
    assert today({**DRAFT, "opponent": "MIA"}) is None


def test_today_counts_a_thin_fit_as_resolve_does(today):
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[
                    _player(
                        1,
                        "Thin",
                        shot_zones=_zone_diet(0.4, 0.2),
                        diet_thin={"shot_zones": True},
                    ),
                    _player(2, "Solid", shot_zones=_zone_diet(0.4, 0.2)),
                    _player(3, "Rim Runner", shot_zones=_zone_diet(0.1, 0.5)),
                    _player(
                        4,
                        "Thunder",
                        team_id=OKC,
                        tricode="OKC",
                        shot_zones=_zone_diet(0.45, 0.2),
                    ),
                ]
            )
        }
    )

    assert today(matchups=matchups)["fit_count"] == 2


def test_today_counts_nobody_when_the_pool_is_unavailable(today):
    matchups = FakeMatchups(
        {
            GAME_ID: _matchup(
                players=[],
                participants={
                    "status": "unavailable",
                    "source": "player_pool",
                    "context": None,
                    "unavailable_reason": "player_pool_unavailable",
                },
            )
        }
    )

    fired = today(matchups=matchups)

    assert fired["game"]["game_id"] == GAME_ID
    assert fired["fit_count"] == 0


def test_today_reads_the_game_through_a_callers_matchup_reader_when_given_one():
    own = FakeMatchups()
    given = FakeMatchups(
        {GAME_ID: _matchup(players=[_player(2, "Rim Runner", shot_zones=_zone_diet(0.1, 0.5))])}
    )
    service = TargetResolutionService(targets=SimpleNamespace(), slates=FakeSlate(), matchups=own)

    fired = service.today(DRAFT, matchups=given)

    # The preview holds one Publication generation and reads this game's
    # Matchup from it; the service's own reader is not consulted.
    assert own.calls == []
    assert given.calls == [GAME_ID]
    assert fired["fit_count"] == 0


# --- routes ----------------------------------------------------------------


#: A live entry and an idle one, so the route's serialization is exercised
#: over the whole documented shape rather than only its emptiest case.
RESOLVED = {
    "slate_date": SLATE_DATE,
    "targets": [
        {
            "target": {
                "id": 6,
                "opponent": "OKC",
                "title": "OKC vs Corner 3 ≥ 40%",
                "note": None,
                "qualifiers": [CORNER_THREE],
                "created_at": "2026-09-05T12:00:00+00:00",
                "updated_at": "2026-09-05T12:00:00+00:00",
            },
            "game": {
                "game_id": GAME_ID,
                "scheduled_at": TIP_OFF,
                "status": {"state": "scheduled", "label": "Scheduled"},
                "opponent": {
                    "team_id": OKC,
                    "tricode": "OKC",
                    "name": "Oklahoma City Thunder",
                },
                "opposing_team": {
                    "team_id": LAL,
                    "tricode": "LAL",
                    "name": "Los Angeles Lakers",
                },
                "away": {
                    "team_id": LAL,
                    "tricode": "LAL",
                    "name": "Los Angeles Lakers",
                },
                "home": {
                    "team_id": OKC,
                    "tricode": "OKC",
                    "name": "Oklahoma City Thunder",
                },
            },
            "context": [],
            "availability": {
                "status": "available",
                "source": "player_pool",
                "context": "posted_markets",
                "unavailable_reason": None,
            },
            "players": [],
        },
        {
            "target": {
                "id": 7,
                "opponent": "MIA",
                "title": "MIA vs Corner 3 ≥ 40%",
                "note": None,
                "qualifiers": [CORNER_THREE],
                "created_at": "2026-09-05T12:00:00+00:00",
                "updated_at": "2026-09-05T12:00:00+00:00",
            },
            "game": None,
            "context": [],
            "availability": {
                "status": "unavailable",
                "source": None,
                "context": None,
                "unavailable_reason": "opponent_idle",
            },
            "players": [],
        },
    ],
}


@pytest.fixture
def resolution_service(dependencies):
    """Replace the resolver in the application graph, as ARCHITECTURE.md asks.

    The route resolves its service through the app-factory dependency
    container, so the test replaces the graph rather than reaching into the
    route module's import.
    """

    dependencies.target_resolution_service = Mock(name="target_resolution_service")
    return dependencies.target_resolution_service


def test_the_resolve_route_returns_the_resolution_for_the_requested_date(
    client, authenticate, resolution_service
):
    headers = authenticate()
    resolution_service.resolve.return_value = RESOLVED

    response = client.get(f"/api/user/targets/resolve?date={SLATE_DATE}", headers=headers)

    assert response.status_code == 200
    body = response.get_json()
    assert body == {"success": True, **RESOLVED}
    # The Slate's own side markers reach the wire, so a client can print
    # "AWAY @ HOME" without knowing which side the Target aims at.
    live = body["targets"][0]["game"]
    assert (live["away"]["tricode"], live["home"]["tricode"]) == ("LAL", "OKC")
    assert live["home"] == live["opponent"]
    assert live["away"] == live["opposing_team"]
    assert body["targets"][1]["game"] is None
    resolution_service.resolve.assert_called_once_with("test-uid", requested_date=SLATE_DATE, fallback=None)


def test_the_resolve_route_forwards_an_absent_date_unchanged(client, authenticate, resolution_service):
    headers = authenticate()
    resolution_service.resolve.return_value = RESOLVED

    response = client.get("/api/user/targets/resolve", headers=headers)

    assert response.status_code == 200
    resolution_service.resolve.assert_called_once_with("test-uid", requested_date=None, fallback=None)


def test_the_resolve_route_reports_a_malformed_date_as_invalid_input(
    client, authenticate, resolution_service
):
    headers = authenticate()
    resolution_service.resolve.side_effect = InvalidInputError("The slate date must use YYYY-MM-DD.")

    response = client.get("/api/user/targets/resolve?date=16-01-2026", headers=headers)

    assert response.status_code == 400
    assert response.get_json()["error"] == {
        "code": "invalid_input",
        "message": "The slate date must use YYYY-MM-DD.",
    }


def test_the_resolve_route_reports_an_unexpected_failure_safely(client, authenticate, resolution_service):
    headers = authenticate()
    resolution_service.resolve.side_effect = RuntimeError("stored facts are wrong")

    response = client.get("/api/user/targets/resolve", headers=headers)

    assert response.status_code == 500
    assert response.get_json()["error"] == {
        "code": "operation_failed",
        "message": "Failed to resolve targets.",
    }


def test_the_resolve_route_refuses_an_unauthenticated_caller(client, authenticate, resolution_service):
    authenticate()

    response = client.get("/api/user/targets/resolve")

    assert response.status_code == 401
    assert response.get_json()["error"]["code"] == "authentication_required"
    resolution_service.resolve.assert_not_called()


# --- parity with a real MatchupService -------------------------------------
#
# Every test above drives a hand-built matchup document, which can drift from
# what MatchupService actually emits. This section composes the real service
# from the same fake seams tests/services/test_matchup_service.py uses and
# asserts the resolver reports that service's own numbers.


PARITY_SLATE_DATE = "2026-01-15"
CURRY = 201939
LEBRON = 2544
EMBIID = 203954
TATUM = 1628369
ROOKIE = 1642000

#: A complete five-zone partition per player, so the Diet is usable at all.
PARITY_ZONES = {
    LEBRON: {
        "Corner 3": 0.35,
        "Restricted Area": 0.25,
        "In The Paint (Non-RA)": 0.15,
        "Mid-Range": 0.15,
        "Above the Break 3": 0.10,
    },
    CURRY: {
        "Corner 3": 0.40,
        "Restricted Area": 0.20,
        "In The Paint (Non-RA)": 0.15,
        "Mid-Range": 0.15,
        "Above the Break 3": 0.10,
    },
    EMBIID: {
        "Corner 3": 0.10,
        "Restricted Area": 0.50,
        "In The Paint (Non-RA)": 0.20,
        "Mid-Range": 0.10,
        "Above the Break 3": 0.10,
    },
    TATUM: {
        "Corner 3": 0.50,
        "Restricted Area": 0.20,
        "In The Paint (Non-RA)": 0.10,
        "Mid-Range": 0.10,
        "Above the Break 3": 0.10,
    },
    ROOKIE: {
        "Corner 3": 0.45,
        "Restricted Area": 0.20,
        "In The Paint (Non-RA)": 0.15,
        "Mid-Range": 0.10,
        "Above the Break 3": 0.10,
    },
}
#: Curry's attempts fall under the Base's per-game floor, so his Diet is thin.
PARITY_ZONE_VOLUME = {
    LEBRON: 80.0,
    CURRY: 2.0,
    EMBIID: 60.0,
    TATUM: 60.0,
    ROOKIE: 80.0,
}
PARITY_SCORING = {
    LEBRON: 25.4,
    CURRY: 30.0,
    EMBIID: 20.0,
    TATUM: 27.0,
    ROOKIE: 12.0,
}
#: The rookie's Diet clears every Diet floor; his Season rate does not, which
#: is one of the legs of the Matchup's thin rule that a Diet-only reading of
#: it would miss entirely.
PARITY_GAME_COUNT = {
    LEBRON: 20,
    CURRY: 20,
    EMBIID: 20,
    TATUM: 20,
    ROOKIE: 3,
}


class _ParityEvents(NoNeighbourEvents, matchup_doubles.RecordedEvents):
    """The matchup double, widened with the read a Slate Date makes."""

    def get_events_between(self, season, start, end):
        assert season == matchup_doubles.SEASON
        return [
            event for event in self.events if start <= datetime.fromisoformat(event["scheduled_at"]) < end
        ]


class _ParityLogs:
    def get_player_summaries(self, season, player_ids):
        return {
            player_id: PlayerSeasonLogSummary(
                season=season,
                player_id=player_id,
                season_rate=PlayerSeasonRate(
                    season=season,
                    player_id=player_id,
                    game_count=PARITY_GAME_COUNT[player_id],
                    total_minutes=700,
                    per_game={"PTS": PARITY_SCORING[player_id]},
                    per_minute={"PTS": PARITY_SCORING[player_id] / 35},
                ),
                last_ten_minutes=(34.0,),
            )
            for player_id in player_ids
        }

    def get_read_freshness(self, season):
        return PlayerGameLogReadFreshness("fresh", matchup_doubles.RETRIEVED_AT)


class _ParityDiets:
    def get_for_players(self, season, player_ids):
        return PlayerDietResult(
            season=season,
            players={
                player_id: tuple(
                    StoredPlayerDietFact(
                        player_id,
                        "shot_zones",
                        slice_key,
                        share,
                        PARITY_ZONE_VOLUME[player_id],
                        20,
                        "field_goal_attempts",
                        "nba_stats",
                        matchup_doubles.RETRIEVED_AT,
                    )
                    for slice_key, share in PARITY_ZONES[player_id].items()
                )
                for player_id in player_ids
            },
            observations=(
                StoredPlayerDietObservation("shot_zones", "available", None, matchup_doubles.RETRIEVED_AT),
            ),
            baselines={("shot_zones", slice_key): PlayerDietBaseline(0.2, 0.05) for slice_key in SHOT_ZONES},
        )


@pytest.fixture
def parity(targets):
    """A real MatchupService and SlateService over the matchup's own doubles."""

    settings = RuntimeSettings(
        environment="testing",
        nba=NBASeasonSettings(current_season=matchup_doubles.SEASON),
    )
    events = _ParityEvents()
    pool = PlayerPool(
        players=(
            PoolPlayer(
                LEBRON, "LeBron James", matchup_doubles.LAL, ("PTS", "FGA"), {"prizepicks": ("PTS", "FGA")}
            ),
            PoolPlayer(CURRY, "Stephen Curry", matchup_doubles.LAL, ("PTS",), {"prizepicks": ("PTS",)}),
            PoolPlayer(EMBIID, "Joel Embiid", matchup_doubles.LAL, ("PTS",), {"prizepicks": ("PTS",)}),
            PoolPlayer(ROOKIE, "Rookie Wing", matchup_doubles.LAL, ("PTS",), {"prizepicks": ("PTS",)}),
            PoolPlayer(TATUM, "Jayson Tatum", matchup_doubles.BOS, ("PTS",), {"prizepicks": ("PTS",)}),
        ),
        team_counts={matchup_doubles.LAL: 4, matchup_doubles.BOS: 1},
        freshness={
            "status": "fresh",
            "retrieved_at": matchup_doubles.RETRIEVED_AT.isoformat(),
            "providers": {},
        },
    )
    matchup_service = MatchupService(
        event_catalog=events,
        player_pool=matchup_doubles.RecordedPool(pool),
        player_logs=_ParityLogs(),
        player_diets=_ParityDiets(),
        team_matchups=matchup_doubles.RecordedTeamWindows(
            matchup_doubles._window(), matchup_doubles._window(last_15=True)
        ),
        stats_freshness=SimpleNamespace(get=lambda: StatsFreshness(matchup_doubles.RETRIEVED_AT)),
        settings=settings,
        clock=lambda: matchup_doubles.NOW,
    )
    slate_service = SlateService(events, settings=settings, clock=lambda: matchup_doubles.NOW)
    return SimpleNamespace(
        matchups=matchup_service,
        resolver=TargetResolutionService(targets=targets, slates=slate_service, matchups=matchup_service),
    )


def _parity_target(targets, threshold=0.3):
    return targets.create_target(
        OWNER,
        opponent="BOS",
        qualifiers=[
            {
                "base": "shot_zones",
                "slice_key": "Corner 3",
                "comparator": "at_or_above",
                "threshold": threshold,
            }
        ],
    )


def test_resolution_reports_the_real_matchups_own_shares_thin_and_ordering(targets, parity):
    _parity_target(targets)

    expected = parity.matchups.get_matchup(game_id=matchup_doubles.GAME_ID)
    resolved = parity.resolver.resolve(OWNER, requested_date=PARITY_SLATE_DATE)["targets"][0]

    by_id = {player["canonical_id"]: player for player in expected["players"]}
    # The opponent's own player clears the qualifier and must still be absent;
    # the third Laker fails it. Neither is a vacuous filter.
    assert by_id[TATUM]["diet_shares"]["shot_zones"]
    assert [player["canonical_id"] for player in resolved["players"]] == [
        CURRY,
        LEBRON,
        ROOKIE,
    ]
    assert [player["canonical_id"] for player in expected["players"]][:2] == [
        CURRY,
        TATUM,
    ]

    for fit in resolved["players"]:
        source = by_id[fit["canonical_id"]]
        zone = next(row for row in source["diet_shares"]["shot_zones"] if row["key"] == "Corner 3")
        assert fit["shares"] == [
            {
                "base": "shot_zones",
                "slice_key": "Corner 3",
                "share": zone["season"]["share"],
                "league_average_share": zone["season"]["league_average_share"],
            }
        ]
        assert fit["thin"] is source["diet_thin"]["shot_zones"]
        assert fit["season_scoring"] == source["season_scoring"]
        assert fit["posted_markets"] == source["posted_markets"]
        assert fit["injury_badge_ref"] == source["injury_badge_ref"]

    # Thin is a real distinction here, not the same answer for everyone, and
    # the rookie is thin only because of a leg no Diet-only rule would see.
    assert [fit["thin"] for fit in resolved["players"]] == [True, False, True]


def test_resolution_reports_the_real_matchups_own_defense_sheet(targets, parity):
    _parity_target(targets)

    expected = parity.matchups.get_matchup(game_id=matchup_doubles.GAME_ID)
    resolved = parity.resolver.resolve(OWNER, requested_date=PARITY_SLATE_DATE)["targets"][0]

    opponent_sheet = next(team for team in expected["teams"] if team["team_id"] == matchup_doubles.BOS)[
        "defense_sheet"
    ]["shot_zones"]
    league_sheet = expected["league"]["defense_sheet"]["shot_zones"]
    corner_rows = [row for row in opponent_sheet if row["key"].startswith("Corner 3:")]
    assert corner_rows

    context = resolved["context"][0]
    assert context["availability"] == {
        window: expected["league"]["surface_availability"]["shot_zones"][window]
        for window in ("season", "last_15")
    }
    assert context["metrics"] == [
        {
            "key": row["key"],
            "label": row["label"],
            "markets": row["markets"],
            "opponent": {"season": row["season"], "last_15": row["last_15"]},
            "league": {
                "season": next(item for item in league_sheet if item["key"] == row["key"])["season"],
                "last_15": next(item for item in league_sheet if item["key"] == row["key"])["last_15"],
            },
        }
        for row in corner_rows
    ]
    assert resolved["availability"] == {
        **expected["experience"]["sections"]["participants"],
        "source": expected["experience"]["player_source"],
    }
    assert resolved["game"]["game_id"] == expected["game"]["game_id"]
    assert resolved["game"]["scheduled_at"] == expected["game"]["scheduled_at"]
    for side in ("away", "home"):
        assert resolved["game"][side] == {
            "team_id": expected["game"][f"{side}_team"]["team_id"],
            "tricode": expected["game"][f"{side}_team"]["tricode"],
            "name": expected["game"][f"{side}_team"]["name"],
        }
    # BOS hosts, and BOS is what this Target aims at.
    assert resolved["game"]["home"] == resolved["game"]["opponent"]
    assert resolved["game"]["away"] == resolved["game"]["opposing_team"]


@pytest.mark.parametrize(
    ("comparator", "minutes", "out", "expected"),
    [
        ("under", 20, True, 1),
        ("at_least", 20, True, 0),
        ("under", 0, True, 0),
        ("at_least", 0, True, 1),
        ("at_least", 20, False, 1),
    ],
)
def test_defender_conditions_read_tonights_out_evidence(targets, resolve, comparator, minutes, out, expected):
    created = _create(targets)
    original_list = targets.list_targets

    def listed(uid):
        rows = original_list(uid)
        rows[0]["conditions"] = {
            "defender": {"player_id": 99, "comparator": comparator, "minutes": minutes},
            "from": None,
            "to": None,
        }
        return rows

    targets.list_targets = listed
    game = _game()
    matchup = _matchup(game=game)
    matchup["injuries"] = {
        "teams": [
            {
                "team_id": OKC,
                "entries": [
                    {"canonical_player_id": 99, "canonical_status": "Out" if out else "Questionable"}
                ],
            }
        ]
    }
    result = resolve(slate=FakeSlate(games=[game]), matchups=FakeMatchups({game["game_id"]: matchup}))
    assert result["targets"][0]["target"]["id"] == created["id"]
    assert len(result["targets"][0]["players"]) == expected


@pytest.mark.parametrize(
    ("start", "end", "count"), [(SLATE_DATE, SLATE_DATE, 1), ("2099-01-01", None, 0), (None, "2000-01-01", 0)]
)
def test_resolve_date_conditions_are_inclusive(targets, resolve, start, end, count):
    created = _create(targets)
    targets.update_target(OWNER, created["id"], changes={"conditions": {"from": start, "to": end}})
    result = resolve()
    assert len(result["targets"][0]["players"]) == count


# --- one Publication snapshot per resolve (perf, #274-perf) ----------------
#
# Before this change, ``_resolve_target`` called ``matchups.get_matchup``
# once per distinct game, and the production ``MatchupService.get_matchup``
# captures its own Publication snapshot, decodes its own injuries, and reads
# its own league-wide team windows and Diet baselines on every call. These
# tests pin ``resolve``'s promise, mirroring the preview's own (#253): one
# snapshot for the whole request, no injury provider call, and no repeated
# league-wide read for work that is identical across games.


class _FakeSnapshot:
    """A minimal Publication snapshot stand-in for a real ``MatchupService``.

    A real ``MatchupService`` composing over a caller-supplied snapshot always
    calls ``.metadata()`` for the response's provenance block, so a bare
    generation string is not enough once the composer is real rather than a
    pure recording double.
    """

    def __init__(self, generation):
        self.generation = generation

    def metadata(self):
        return {
            "streams": {},
            "mixed_cutoff": False,
            "mixed_freshness": False,
            "coverage_cutoffs": [],
        }


class _AdvancingPublicationReader:
    """Every capture is a new generation, so two captures can never agree."""

    def __init__(self):
        self.calls = []

    def snapshot(self, stream_keys, *, season, projection_only_keys=None):
        self.calls.append((tuple(stream_keys), season, projection_only_keys))
        return _FakeSnapshot(f"generation-{len(self.calls)}")


class _RecordedSnapshotMatchups:
    """A ``SnapshotMatchupComposer`` recording every call's generation."""

    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []

    def get_matchup_from_snapshot(self, *, game_id, publication_snapshot, injuries, compose_cache=None):
        self.calls.append((game_id, publication_snapshot, injuries))
        return self.payloads[game_id]

    def get_matchup(self, *, game_id):
        raise AssertionError("resolve must compose every game from its one captured snapshot")


class _GenericLogs:
    """A ``player_logs`` seam serving whatever players a game requests."""

    def get_player_summaries(self, season, player_ids):
        return {
            player_id: PlayerSeasonLogSummary(
                season=season,
                player_id=player_id,
                season_rate=PlayerSeasonRate(
                    season=season,
                    player_id=player_id,
                    game_count=20,
                    total_minutes=700,
                    per_game={"PTS": 20.0},
                    per_minute={"PTS": 20.0 / 35},
                ),
                last_ten_minutes=(20.0,),
            )
            for player_id in player_ids
        }

    def get_read_freshness(self, season):
        return PlayerGameLogReadFreshness("fresh", matchup_doubles.RETRIEVED_AT)


class _CountingDiets:
    """A Diet reader honoring ``baseline_cache`` the way the real repository does.

    ``build_calls`` only increments on a cache miss, so it counts how many
    times the league-wide baseline population was actually built rather than
    how many times a game asked for one -- proving the shared cache, not the
    reader's own memory, is what prevented a rebuild.
    """

    def __init__(self):
        self.build_calls = 0
        self.get_calls = []

    def get_for_players(
        self,
        season,
        player_ids,
        *,
        publication_snapshot=None,
        connection=None,
        baseline_cache=None,
    ):
        self.get_calls.append(tuple(player_ids))
        key = (season, getattr(publication_snapshot, "generation", publication_snapshot))
        if baseline_cache is not None and key in baseline_cache:
            baselines = baseline_cache[key]
        else:
            self.build_calls += 1
            baselines = {("shot_zones", "Corner 3"): PlayerDietBaseline(0.2, 0.05)}
            if baseline_cache is not None:
                baseline_cache[key] = baselines
        return PlayerDietResult(
            season=season,
            players={
                player_id: (
                    StoredPlayerDietFact(
                        player_id,
                        "shot_zones",
                        "Corner 3",
                        0.45,
                        100.0,
                        20,
                        "field_goal_attempts",
                        "nba_stats",
                        matchup_doubles.RETRIEVED_AT,
                    ),
                )
                for player_id in player_ids
            },
            observations=(),
            baselines=baselines,
        )


class _StoredNoInjuries:
    """A stored-only injury reader that never reaches a provider."""

    def get_injuries(self, *, event, season, pool_players):
        return unavailable_injury_result("disabled")


def _resolution_settings():
    return RuntimeSettings(
        environment="testing",
        nba=NBASeasonSettings(current_season=matchup_doubles.SEASON),
    )


def test_resolve_captures_exactly_one_publication_snapshot_across_games(targets):
    """Three Targets across two games still capture one generation, not one per game."""

    okc_game_id, mia_game_id = "0022500900", "0022500901"
    okc_game = _game(
        game_id=okc_game_id,
        away=(LAL, "LAL", "Los Angeles Lakers"),
        home=(OKC, "OKC", "Oklahoma City Thunder"),
    )
    mia_game = _game(
        game_id=mia_game_id,
        away=(MIA, "MIA", "Miami Heat"),
        home=(DEN, "DEN", "Denver Nuggets"),
    )
    _create(targets, opponent="OKC", qualifiers=(CORNER_THREE,))
    _create(targets, opponent="MIA", qualifiers=(LOW_RIM,))
    _create(targets, opponent="DEN", qualifiers=(TRANSITION,))
    reader = _AdvancingPublicationReader()
    composer = _RecordedSnapshotMatchups(
        {
            okc_game_id: _matchup(game=okc_game),
            mia_game_id: _matchup(game=mia_game),
        }
    )
    service = TargetResolutionService(
        targets=targets,
        slates=FakeSlate(games=[okc_game, mia_game]),
        matchups=composer,
        publication_reader=reader,
        injuries=object(),
        settings=_resolution_settings(),
    )

    result = service.resolve(OWNER, requested_date=SLATE_DATE)

    assert len(result["targets"]) == 3
    assert len(reader.calls) == 1
    assert {call[0] for call in composer.calls} == {okc_game_id, mia_game_id}
    # Every compose call shares the one captured generation and the one
    # injected stored-only injury reader -- never a second capture.
    assert {call[1].generation for call in composer.calls} == {"generation-1"}
    assert {call[2] for call in composer.calls} == {service.injuries}


def test_resolve_never_reaches_the_injury_provider(targets):
    """``resolve`` reads stored injuries only; like ``get_matchup``, it never
    reaches the provider.
    """

    provider = Mock(name="injury_report")
    provider.get_snapshot.side_effect = ProviderUnavailableError("injury report down")
    repository = Mock(name="injury_snapshots")
    repository.get.return_value = None
    repository.get_latest_source.return_value = None
    injury_service = MatchupInjuryService(
        provider=provider,
        snapshot_repository=repository,
        athlete_catalog=Mock(name="athletes"),
        enabled=True,
        permission_granted=True,
        clock=lambda: matchup_doubles.NOW,
    )
    matchup_service = matchup_doubles._service(injuries=injury_service)
    slate = FakeSlate(
        games=[
            _game(
                game_id=matchup_doubles.GAME_ID,
                away=(matchup_doubles.LAL, "LAL", "Los Angeles Lakers"),
                home=(matchup_doubles.BOS, "BOS", "Boston Celtics"),
            )
        ]
    )
    _create(targets, opponent="BOS", qualifiers=(CORNER_THREE,))
    service = TargetResolutionService(
        targets=targets,
        slates=slate,
        matchups=matchup_service,
        publication_reader=_AdvancingPublicationReader(),
        injuries=StoredMatchupInjuryReader(injury_service),
        settings=_resolution_settings(),
    )

    result = service.resolve(OWNER, requested_date=SLATE_DATE)

    assert result["targets"][0]["game"]["game_id"] == matchup_doubles.GAME_ID
    provider.get_snapshot.assert_not_called()
    repository.publish.assert_not_called()
    repository.replace_from_source.assert_not_called()
    # The Matchup route's own read would refresh on this same stale evidence,
    # so this is exactly what a regression back to the live reader catches.
    matchup_service.get_matchup(game_id=matchup_doubles.GAME_ID)
    provider.get_snapshot.assert_not_called()


def test_resolve_shares_team_windows_and_diet_baselines_across_games(targets):
    """Two games sharing a date should share their window and baseline reads.

    Both games are scheduled on the same date, so ``(season, window_games,
    as_of)`` is identical for both: the season window and the Last-15 window
    should each be read once, not once per game, and the league-wide Diet
    baseline population -- identical for both games under one generation --
    should be built once rather than rebuilt per game.
    """

    okc_game_id, den_game_id = "0022500910", "0022500911"
    scheduled_at = "2026-01-15T00:30:00+00:00"  # before matchup_doubles.NOW

    def _event(game_id, *, home_id, home_name, home_tricode, away_id, away_name, away_tricode):
        return {
            "nba_game_id": game_id,
            "season": matchup_doubles.SEASON,
            "scheduled_at": scheduled_at,
            "status_text": "Scheduled",
            "status_code": 1,
            "postponed_status": None,
            "postponement_evidence": None,
            "classification": "Regular Season",
            "home_team_id": home_id,
            "home_team_name": home_name,
            "home_team_tricode": home_tricode,
            "away_team_id": away_id,
            "away_team_name": away_name,
            "away_team_tricode": away_tricode,
            "home_team": {"id": home_id, "name": home_name, "tricode": home_tricode},
            "away_team": {"id": away_id, "name": away_name, "tricode": away_tricode},
        }

    events = [
        _event(
            okc_game_id,
            home_id=OKC,
            home_name="Oklahoma City Thunder",
            home_tricode="OKC",
            away_id=LAL,
            away_name="Los Angeles Lakers",
            away_tricode="LAL",
        ),
        _event(
            den_game_id,
            home_id=DEN,
            home_name="Denver Nuggets",
            home_tricode="DEN",
            away_id=MIA,
            away_name="Miami Heat",
            away_tricode="MIA",
        ),
    ]
    pool = PlayerPool(
        players=(
            PoolPlayer(101, "Laker One", LAL, ("PTS",), {"prizepicks": ("PTS",)}),
            PoolPlayer(102, "Thunder One", OKC, ("PTS",), {"prizepicks": ("PTS",)}),
            PoolPlayer(103, "Heat One", MIA, ("PTS",), {"prizepicks": ("PTS",)}),
            PoolPlayer(104, "Nugget One", DEN, ("PTS",), {"prizepicks": ("PTS",)}),
        ),
        team_counts={LAL: 1, OKC: 1, MIA: 1, DEN: 1},
        freshness={
            "status": "fresh",
            "retrieved_at": matchup_doubles.RETRIEVED_AT.isoformat(),
            "providers": {},
        },
    )
    team_matchups = matchup_doubles.RecordedTeamWindows(
        matchup_doubles._window(), matchup_doubles._window(last_15=True)
    )
    diets = _CountingDiets()
    matchup_service = MatchupService(
        event_catalog=matchup_doubles.RecordedEvents(events=events),
        player_pool=matchup_doubles.RecordedPool(pool),
        player_logs=_GenericLogs(),
        player_diets=diets,
        team_matchups=team_matchups,
        stats_freshness=SimpleNamespace(get=lambda: StatsFreshness(matchup_doubles.RETRIEVED_AT)),
        settings=_resolution_settings(),
        clock=lambda: matchup_doubles.NOW,
    )
    slate = FakeSlate(
        games=[
            _game(
                game_id=okc_game_id,
                away=(LAL, "LAL", "Los Angeles Lakers"),
                home=(OKC, "OKC", "Oklahoma City Thunder"),
            ),
            _game(
                game_id=den_game_id,
                away=(MIA, "MIA", "Miami Heat"),
                home=(DEN, "DEN", "Denver Nuggets"),
            ),
        ]
    )
    _create(targets, opponent="OKC", qualifiers=(CORNER_THREE,))
    _create(targets, opponent="DEN", qualifiers=(CORNER_THREE,))
    service = TargetResolutionService(
        targets=targets,
        slates=slate,
        matchups=matchup_service,
        publication_reader=_AdvancingPublicationReader(),
        injuries=_StoredNoInjuries(),
        settings=_resolution_settings(),
    )

    result = service.resolve(OWNER, requested_date=SLATE_DATE)

    assert len(result["targets"]) == 2
    # One season window, one Last-15 window -- not one pair per game.
    assert len(team_matchups.calls) == 2
    assert {call[1] for call in team_matchups.calls} == {None, 15}
    # Both games resolve to the same Eastern as-of date, whatever it is --
    # the shared cache is what's under test, not the exact date.
    assert len({call[2] for call in team_matchups.calls}) == 1
    # The league-wide baseline population is identical for both games under
    # one generation, so it must be built exactly once even though both
    # games ask for it.
    assert len(diets.get_calls) == 2
    assert diets.build_calls == 1


# --- the composed-Matchup cache and snapshot reuse (#422) -------------------


class _StoredGeneration:
    """A publication reader whose generation a cache key can be built from."""

    captures_published_season = True

    def __init__(self, generation=(("player_game_logs", "pub-1", 1, 7),)):
        self.generation_value = generation
        self.captures = 0

    def generation(self, stream_keys, *, season=None):
        return self.generation_value

    def snapshot(self, stream_keys, *, season, projection_only_keys=None):
        self.captures += 1
        return SimpleNamespace(generation=self.generation_value, retained_history=(), season=SEASON_FOR_CACHE)


SEASON_FOR_CACHE = "2025-26"


class _DictRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def setex(self, key, ttl, payload):
        self.values[key] = payload


def _cached_resolution(targets, composer, reader, redis_client, *, reuse=True, game=None):
    from app.services.matchup_reuse import ComposedMatchupCache, PublicationSnapshotReuse

    return TargetResolutionService(
        targets=targets,
        slates=FakeSlate(games=[game or _game()]),
        matchups=composer,
        publication_reader=reader,
        injuries=object(),
        settings=_resolution_settings(),
        snapshot_reuse=PublicationSnapshotReuse() if reuse else None,
        matchup_cache=ComposedMatchupCache(redis_client),
    )


def test_a_cached_resolve_is_byte_identical_and_composes_each_game_once(targets):
    import json

    _create(targets, opponent="OKC", qualifiers=(CORNER_THREE,))
    composer = _RecordedSnapshotMatchups({GAME_ID: _matchup()})
    reader, redis_client = _StoredGeneration(), _DictRedis()
    uncached = TargetResolutionService(
        targets=targets,
        slates=FakeSlate(),
        matchups=_RecordedSnapshotMatchups({GAME_ID: _matchup()}),
        publication_reader=reader,
        injuries=object(),
        settings=_resolution_settings(),
    ).resolve(OWNER, requested_date=SLATE_DATE)

    service = _cached_resolution(targets, composer, reader, redis_client)
    miss = service.resolve(OWNER, requested_date=SLATE_DATE)
    hit = _cached_resolution(targets, composer, reader, redis_client).resolve(
        OWNER, requested_date=SLATE_DATE
    )

    assert len(composer.calls) == 1
    assert json.dumps(hit, sort_keys=True) == json.dumps(miss, sort_keys=True)
    assert json.dumps(hit, sort_keys=True) == json.dumps(uncached, sort_keys=True)
    assert [t["game"]["game_id"] for t in hit["targets"]] == [GAME_ID]


def test_resolve_reuses_one_snapshot_across_requests_until_the_generation_moves(targets):
    _create(targets, opponent="OKC", qualifiers=(CORNER_THREE,))
    composer = _RecordedSnapshotMatchups({GAME_ID: _matchup()})
    reader, redis_client = _StoredGeneration(), _DictRedis()
    service = _cached_resolution(targets, composer, reader, redis_client)

    service.resolve(OWNER, requested_date=SLATE_DATE)
    service.resolve(OWNER, requested_date=SLATE_DATE)
    assert reader.captures == 1

    reader.generation_value = (("player_game_logs", "pub-2", 1, 8),)
    service.resolve(OWNER, requested_date=SLATE_DATE)

    assert reader.captures == 2
    assert len(composer.calls) == 2


def test_resolve_recomposes_a_game_whose_state_changed(targets):
    _create(targets, opponent="OKC", qualifiers=(CORNER_THREE,))
    composer = _RecordedSnapshotMatchups({GAME_ID: _matchup()})
    reader, redis_client = _StoredGeneration(), _DictRedis()
    _cached_resolution(targets, composer, reader, redis_client).resolve(OWNER, requested_date=SLATE_DATE)
    final = dict(_game(), status={"state": "final", "label": "Final"})

    _cached_resolution(targets, composer, reader, redis_client, game=final).resolve(
        OWNER, requested_date=SLATE_DATE
    )

    assert len(composer.calls) == 2


def test_resolve_recomposes_when_one_providers_pool_stamp_moves(targets):
    _create(targets, opponent="OKC", qualifiers=(CORNER_THREE,))
    composer = _RecordedSnapshotMatchups({GAME_ID: _matchup()})
    reader, redis_client = _StoredGeneration(), _DictRedis()

    class PooledSlate(FakeSlate):
        def __init__(self, underdog):
            super().__init__()
            self.underdog = underdog

        def get_slate(self, requested_date=None):
            slate = super().get_slate(requested_date)
            slate["freshness"]["pool"] = {
                "providers": {
                    "dabble": {"status": "fresh", "retrieved_at": "12:30"},
                    "underdog": {"status": "fresh", "retrieved_at": self.underdog},
                }
            }
            return slate

    def resolve(underdog):
        service = _cached_resolution(targets, composer, reader, redis_client)
        service.slates = PooledSlate(underdog)
        service.resolve(OWNER, requested_date=SLATE_DATE)
        return len(composer.calls)

    assert [resolve("12:31"), resolve("12:31"), resolve("12:32")] == [1, 1, 2]


def test_resolve_hands_the_slates_schedule_and_pool_blocks_to_the_matchup_reader(targets):
    from app.services.matchup_snapshot import SnapshotMatchups

    _create(targets, opponent="OKC", qualifiers=(CORNER_THREE,))

    class Spy(SnapshotMatchups):
        seen: ClassVar = []

        def get_matchup(self, *, game_id, game=None, pool=None, schedule=None):
            self.seen.append((pool, schedule))
            return _matchup()

    class Slate(FakeSlate):
        def get_slate(self, requested_date=None):
            slate = super().get_slate(requested_date)
            slate["freshness"] = {
                "schedule": {"status": "fresh", "retrieved_at": "S"},
                "pool": {"status": "fresh", "providers": {}},
            }
            return slate

    TargetResolutionService(
        targets=targets,
        slates=Slate(),
        matchups=Spy(None, None, None),
    ).resolve(OWNER, requested_date=SLATE_DATE)

    assert Spy.seen == [({"status": "fresh", "providers": {}}, {"status": "fresh", "retrieved_at": "S"})]


# --- Position and Average Qualifiers (crf04/statsplus#351) -----------------

BOS_ID = 1610612738
WING = {"base": "position", "groups": ["Wing"]}
BIG = {"base": "position", "groups": ["Big"]}
WING_BIG = {"base": "position", "groups": ["Wing", "Big"]}


def _average(stat, threshold, comparator="at_or_above"):
    return {"base": "season_average", "stat": stat, "comparator": comparator, "threshold": threshold}


def _rules_matchup():
    """Three Lakers: a Wing shooting 8 threes, a Big shooting 1, an unlisted shooting 9."""

    matchup = _matchup(
        players=[
            _player(1, "Corner Sniper", shot_zones=_zone_diet(0.4, 0.2), season_scoring=22.0),
            _player(2, "Rim Runner", shot_zones=_zone_diet(0.1, 0.5), season_scoring=14.0),
            _player(3, "Unlisted Guy", shot_zones=_zone_diet(0.5, 0.2), season_scoring=8.0),
        ]
    )
    matchup["as_of"] = {"season": "2025-26"}
    return matchup


def _season_log(player_id, three_attempts):
    from tests import test_target_backtest as bt

    return [
        bt._row(
            player_id,
            game_id=f"{player_id}-{index}",
            team_id=LAL,
            opponent_team_id=BOS_ID,
            three_pointers_attempted=attempts,
        )
        for index, attempts in enumerate(three_attempts)
    ]


@pytest.fixture
def resolve_rules(targets, runtime_settings):
    """Resolve every saved Target with the Position catalog and season logs wired in."""

    from tests import test_target_backtest as bt

    def _resolve(
        *,
        positions=None,
        three_attempts=None,
        game_counts=None,
        with_logs=True,
        with_catalog=True,
        catalog=None,
        shooting_fouls=None,
    ):
        positions = {1: "Wing", 2: "Big", 3: None} if positions is None else positions
        attempts = {1: [8, 8], 2: [1, 1], 3: [9, 9]} if three_attempts is None else three_attempts
        fouls = shooting_fouls or {}
        logs = bt.FakeLogs(
            rows=[
                replace(row, pbp_shooting_fouls_drawn=(fouls.get(pid) or [None] * len(values))[index])
                for pid, values in attempts.items()
                for index, row in enumerate(_season_log(pid, values))
            ],
            game_counts=game_counts,
        )
        service = TargetResolutionService(
            targets=targets,
            slates=FakeSlate(),
            matchups=FakeMatchups({GAME_ID: _rules_matchup()}),
            settings=runtime_settings,
            player_logs=logs if with_logs else None,
            athlete_catalog=catalog or (bt.FakeCatalog(positions) if with_catalog else None),
        )
        resolved = service.resolve(OWNER, requested_date=SLATE_DATE)["targets"]
        return {entry["target"]["title"]: entry for entry in resolved}

    return _resolve


def _fit_names(entry):
    return [player["name"] for player in entry["players"]]


@pytest.mark.parametrize(
    ("qualifiers", "names"),
    [
        ([BIG], ["Rim Runner"]),
        ([WING], ["Corner Sniper"]),
        ([WING_BIG], ["Corner Sniper", "Rim Runner"]),
        ([{"base": "position", "groups": ["Guard"]}], []),
        # An unlisted player meets the Diet rule but never a Position.
        ([CORNER_THREE], ["Corner Sniper", "Unlisted Guy"]),
        ([WING_BIG, CORNER_THREE], ["Corner Sniper"]),
        ([_average("3PA", 5)], ["Corner Sniper", "Unlisted Guy"]),
        ([_average("3PA", 8)], ["Corner Sniper", "Unlisted Guy"]),
        ([_average("3PA", 8.5)], ["Unlisted Guy"]),
        ([_average("3PA", 5, "at_or_below")], ["Rim Runner"]),
        # Per 36 over 34-minute games: 8.47, 0.53 and 9.53.
        ([_average("3PA/36", 8.4)], ["Corner Sniper", "Unlisted Guy"]),
        ([_average("3PA/36", 8.5)], ["Unlisted Guy"]),
        ([WING, _average("3PA", 5)], ["Corner Sniper"]),
        ([BIG, _average("3PA", 5)], []),
        ([WING_BIG, _average("3PA", 0.5), CORNER_THREE], ["Corner Sniper"]),
    ],
)
def test_a_live_target_lists_the_players_meeting_position_and_average_qualifiers(
    targets, resolve_rules, qualifiers, names
):
    created = _create(targets, qualifiers=qualifiers)

    assert _fit_names(resolve_rules()[created["title"]]) == names


def test_each_fit_carries_its_position_and_a_diet_only_fit_is_otherwise_unchanged(targets, resolve_rules):
    created = _create(targets, qualifiers=[CORNER_THREE])

    players = resolve_rules()[created["title"]]["players"]

    assert [(player["name"], player["position"]) for player in players] == [
        ("Corner Sniper", "Wing"),
        ("Unlisted Guy", None),
    ]
    averages = players[0].pop("season_averages")
    assert {stat: averages[stat] for stat in ("PTS", "PTS/36", "3PA", "3PA/36", "REB", "3P%")} == {
        "PTS": 30.0,
        "PTS/36": pytest.approx(31.7647, abs=1e-4),
        "3PA": 8.0,
        "3PA/36": pytest.approx(8.4706, abs=1e-4),
        "REB": 8.0,
        "3P%": 50.0,
    }
    assert players[0] == {
        "canonical_id": 1,
        "name": "Corner Sniper",
        "team_id": LAL,
        "tricode": "LAL",
        "position": "Wing",
        "posted_markets": ["PTS"],
        "injury_badge_ref": None,
        "season_scoring": 22.0,
        "lines": {},
        "line_prices": {},
        # Graded by 3PA, the Corner 3 default: his two 8-attempt games.
        "last_five_games": [
            {"game_id": "1-1", "game_date": "2026-01-16", "value": 8.0},
            {"game_id": "1-0", "game_date": "2026-01-16", "value": 8.0},
        ],
        "thin": False,
        "shares": [
            {"base": "shot_zones", "slice_key": "Corner 3", "share": 0.4, "league_average_share": 0.2}
        ],
    }


class _StoredPositions:
    """Positions as the catalog reader returns them: every stored value, an empty one included."""

    def __init__(self, positions):
        self.positions = positions

    def get_positions(self, season):
        return dict(self.positions)


def test_an_empty_stored_position_leaves_the_player_unlisted(targets, resolve_rules):
    created = _create(targets, qualifiers=[CORNER_THREE])

    resolved = resolve_rules(catalog=_StoredPositions({1: "Wing", 2: "Big", 3: ""}))

    assert [(player["name"], player["position"]) for player in resolved[created["title"]]["players"]] == [
        ("Corner Sniper", "Wing"),
        ("Unlisted Guy", None),
    ]


def test_every_qualifier_kind_has_a_share_and_a_context_entry_with_nulls_for_diet_only_fields(
    targets, resolve_rules
):
    mixed = _create(targets, qualifiers=[WING_BIG, _average("3PA", 5), CORNER_THREE])
    only_rules = _create(targets, qualifiers=[BIG, _average("3PA", 0)])

    resolved = resolve_rules()

    entry = resolved[mixed["title"]]
    assert [(c["base"], c["slice_key"]) for c in entry["context"]] == [
        ("position", None),
        ("season_average", None),
        ("shot_zones", "Corner 3"),
    ]
    assert entry["context"][0] == {
        "base": "position",
        "slice_key": None,
        "label": None,
        "availability": None,
        "metrics": [],
    }
    assert entry["context"][2]["metrics"]
    assert [player["shares"] for player in entry["players"]] == [
        [
            {"base": "position", "slice_key": None, "share": None, "league_average_share": None},
            {"base": "season_average", "slice_key": None, "share": None, "league_average_share": None},
            {"base": "shot_zones", "slice_key": "Corner 3", "share": 0.4, "league_average_share": 0.2},
        ]
    ]
    entry = resolved[only_rules["title"]]
    assert [c["base"] for c in entry["context"]] == ["position", "season_average"]
    assert [(p["name"], [s["base"] for s in p["shares"]]) for p in entry["players"]] == [
        ("Rim Runner", ["position", "season_average"])
    ]


def test_a_season_average_over_too_few_games_is_flagged_thin_not_dropped(targets, resolve_rules):
    created = _create(targets, qualifiers=[_average("3PA", 5)])

    players = resolve_rules(game_counts={1: 3})[created["title"]]["players"]

    assert [(player["name"], player["thin"]) for player in players] == [
        ("Corner Sniper", True),
        ("Unlisted Guy", False),
    ]


def test_a_play_by_play_average_skips_games_without_it_and_is_thin_on_those_games_alone(
    targets, resolve_rules
):
    created = _create(targets, qualifiers=[_average("SFD", 2)])
    position = _create(targets, qualifiers=[WING_BIG])

    # Every season is 20 games long, but only two (or one) carry play-by-play.
    resolved = resolve_rules(shooting_fouls={1: [6, 4], 3: [None, 2]})

    assert [(p["name"], p["thin"]) for p in resolved[created["title"]]["players"]] == [
        ("Corner Sniper", True),
        ("Unlisted Guy", True),
    ]
    assert {p["name"]: p["season_averages"]["SFD"] for p in resolved[position["title"]]["players"]} == {
        "Corner Sniper": 5.0,
        "Rim Runner": None,
    }


def test_a_player_with_no_season_log_never_fits_an_average(targets, resolve_rules):
    created = _create(targets, qualifiers=[_average("3PA", 0)])

    entry = resolve_rules(three_attempts={1: [8, 8], 2: [1, 1]})[created["title"]]

    assert _fit_names(entry) == ["Corner Sniper", "Rim Runner"]


def test_without_the_readers_no_player_has_a_position_or_a_judged_average(targets, resolve_rules):
    diet = _create(targets, qualifiers=[CORNER_THREE])
    big = _create(targets, qualifiers=[BIG])
    average = _create(targets, qualifiers=[_average("3PA", 0)])

    resolved = resolve_rules(with_logs=False, with_catalog=False)

    assert [player["position"] for player in resolved[diet["title"]]["players"]] == [None, None]
    assert resolved[big["title"]]["players"] == []
    assert resolved[average["title"]]["players"] == []


# --- The Target's own stats on each fit -------------------------------------


def test_a_fit_carries_the_targets_default_stat_columns_not_only_points(targets, resolve_rules):
    created = _create(targets, qualifiers=[CORNER_THREE])

    entry = resolve_rules()[created["title"]]

    assert entry["stat_columns"] == ["3PA", "3PA/36", "PTS", "PTS/36"]
    assert [(p["name"], p["season_averages"]["3PA"]) for p in entry["players"]] == [
        ("Corner Sniper", 8.0),
        ("Unlisted Guy", 9.0),
    ]


def test_a_saved_stat_choice_names_the_columns_each_fit_carries(targets, resolve_rules):
    created = targets.create_target(
        OWNER,
        opponent="OKC",
        qualifiers=[CORNER_THREE],
        stat_preferences={"columns": ["AST", "3PA"], "graded_by": "3PA"},
    )

    entry = resolve_rules()[created["title"]]

    assert entry["stat_columns"] == ["AST", "3PA"]
    assert [(p["season_averages"]["AST"], p["season_averages"]["3PA"]) for p in entry["players"]] == [
        (9.0, 8.0),
        (9.0, 9.0),
    ]


def test_a_fit_carries_every_catalogue_stat_so_a_newly_added_column_has_a_value(targets, resolve_rules):
    created = _create(targets, qualifiers=[CORNER_THREE])

    players = resolve_rules()[created["title"]]["players"]

    # REB is in no default column, yet a card that adds and grades by it
    # still has the value to show.
    assert set(players[0]["season_averages"]) == set(TARGET_STAT_KEYS)
    assert [p["season_averages"]["REB"] for p in players] == [8.0, 8.0]


def test_a_fit_with_no_season_log_has_null_stats(targets, resolve_rules):
    created = _create(targets, qualifiers=[CORNER_THREE])

    entry = resolve_rules(with_logs=False)[created["title"]]

    assert [set(p["season_averages"].values()) for p in entry["players"]] == [{None}, {None}]


# --- The graded stat's line and last five on each fit (crf04/statsplus#423) --

SNIPER_LINES = {
    "prizepicks": {"PTS": 20.5, "REB": 6.5},
    "underdog": {"REB": 7.5, "FG3A": 6.5, "STKS": 2.5},
    "novig": {"PTS": 21.5},
}
SNIPER_PRICES = {
    "underdog": {
        "REB": {"over": -110, "under": -120},
        "FG3A": {"over": 105, "under": -135},
        "STKS": {"over": -125, "under": -105},
    },
    "novig": {"PTS": {"over": -111, "under": -106}},
}
#: Corner Sniper's Regular Season rebounds by January day, oldest first.
SNIPER_REBOUNDS = [(1, 3), (2, 9), (3, 4), (4, 7), (5, 6), (6, 10)]


def _graded_fit(targets, *, graded_by, historical=False):
    from datetime import date

    from tests import test_target_backtest as bt

    targets.create_target(
        OWNER,
        opponent="OKC",
        qualifiers=[CORNER_THREE],
        stat_preferences={"columns": ["PTS", "REB", "3PA", "PTS/36", "SB"], "graded_by": graded_by},
    )
    rows = [
        bt._row(
            1, game_id=f"g{day}", game_date=date(2026, 1, day), rebounds=rebounds, opponent_team_id=BOS_ID
        )
        for day, rebounds in SNIPER_REBOUNDS
    ] + [
        bt._row(1, game_id="p1", game_date=date(2026, 4, 20), rebounds=20, season_type="Playoffs"),
    ]
    matchup = _matchup(
        players=[
            _player(
                1,
                "Corner Sniper",
                shot_zones=_zone_diet(0.4, 0.2),
                lines=SNIPER_LINES,
                line_prices=SNIPER_PRICES,
            )
        ],
        historical=historical,
    )
    matchup["as_of"] = {"season": "2025-26"}
    (entry,) = TargetResolutionService(
        targets=targets,
        slates=FakeSlate(),
        matchups=FakeMatchups({GAME_ID: matchup}),
        player_logs=bt.FakeLogs(rows=rows),
    ).resolve(OWNER, requested_date=SLATE_DATE)["targets"]
    (fit,) = entry["players"]
    return fit


def test_a_fit_carries_every_providers_line_and_price_in_the_graded_stat_only(targets):
    fit = _graded_fit(targets, graded_by="REB")

    assert fit["lines"] == {"prizepicks": {"REB": 6.5}, "underdog": {"REB": 7.5}}
    assert fit["line_prices"] == {"underdog": {"REB": {"over": -110, "under": -120}}}


def test_a_fit_graded_by_3pa_carries_the_fg3a_line(targets):
    fit = _graded_fit(targets, graded_by="3PA")

    assert fit["lines"] == {"underdog": {"FG3A": 6.5}}
    assert fit["line_prices"] == {"underdog": {"FG3A": {"over": 105, "under": -135}}}


def test_a_fit_carries_its_last_five_regular_season_games_in_the_graded_stat_newest_first(targets):
    fit = _graded_fit(targets, graded_by="REB")

    assert fit["last_five_games"] == [
        {"game_id": "g6", "game_date": "2026-01-06", "value": 10.0},
        {"game_id": "g5", "game_date": "2026-01-05", "value": 6.0},
        {"game_id": "g4", "game_date": "2026-01-04", "value": 7.0},
        {"game_id": "g3", "game_date": "2026-01-03", "value": 4.0},
        {"game_id": "g2", "game_date": "2026-01-02", "value": 9.0},
    ]
    # The average is over the same six Regular Season games.
    assert fit["season_averages"]["REB"] == 6.5


def test_a_fit_graded_by_a_stat_no_line_is_posted_in_has_no_line_but_keeps_its_last_five(targets):
    fit = _graded_fit(targets, graded_by="PTS/36")

    assert fit["lines"] == {}
    assert fit["line_prices"] == {}
    # 30 points in 34 minutes, per 36.
    assert [round(game["value"], 4) for game in fit["last_five_games"]] == [31.7647] * 5


def test_a_completed_games_fit_withholds_its_last_five_as_the_matchup_does(targets):
    fit = _graded_fit(targets, graded_by="REB", historical=True)

    assert fit["last_five_games"] == []


def test_a_fit_graded_by_sb_carries_the_stks_line(targets):
    fit = _graded_fit(targets, graded_by="SB")

    assert fit["lines"] == {"underdog": {"STKS": 2.5}}
    assert fit["line_prices"] == {"underdog": {"STKS": {"over": -125, "under": -105}}}


def test_a_fits_last_five_and_average_leave_out_playoff_games_in_the_real_log_reader(targets, target_engine):
    from dataclasses import replace
    from datetime import date, timedelta

    from app.services.player_game_log_repository import PlayerGameLogRepository
    from app.services.statistic_catalog import StatisticCatalog
    from tests import test_target_backtest as bt

    logs = PlayerGameLogRepository(
        target_engine,
        statistic_catalog=StatisticCatalog.load_default(),
        stats_surface_season="2025-26",
        clock=lambda: datetime(2026, 5, 1, tzinfo=UTC),
        stats_surface_max_age=timedelta(hours=30),
    )
    regular = [
        bt._row(1, game_id=f"00225000{day:02d}", game_date=date(2026, 1, day), rebounds=rebounds)
        for day, rebounds in SNIPER_REBOUNDS
    ]
    # A later playoff game with 20 rebounds, newer than every Regular Season game.
    playoff = replace(
        bt._row(1, game_id="0042500001", game_date=date(2026, 4, 20), rebounds=20), season_type="Playoffs"
    )
    logs.publish(
        "2025-26",
        [*regular, playoff],
        retrieved_at=datetime(2026, 5, 1, tzinfo=UTC),
        source_provider="nba_stats",
        source_row_count=7,
    )
    targets.create_target(
        OWNER,
        opponent="OKC",
        qualifiers=[CORNER_THREE],
        stat_preferences={"columns": ["REB"], "graded_by": "REB"},
    )
    matchup = _matchup(players=[_player(1, "Corner Sniper", shot_zones=_zone_diet(0.4, 0.2))])
    matchup["as_of"] = {"season": "2025-26"}

    (entry,) = TargetResolutionService(
        targets=targets,
        slates=FakeSlate(),
        matchups=FakeMatchups({GAME_ID: matchup}),
        player_logs=logs,
    ).resolve(OWNER, requested_date=SLATE_DATE)["targets"]

    (fit,) = entry["players"]
    assert [game["value"] for game in fit["last_five_games"]] == [10.0, 6.0, 7.0, 4.0, 9.0]
    assert fit["season_averages"]["REB"] == 6.5


class _NamedPools:
    """A pool reader recording each read; a game's slice is its own id."""

    def __init__(self):
        self.reads = []
        self.connections = []

    def read_games(self, *, season, game_ids, connection=None):
        self.reads.append((season, frozenset(game_ids)))
        self.connections.append(connection)
        return SimpleNamespace(
            season=season,
            game_ids=tuple(sorted(game_ids)),
            event=lambda game_id: None,
            pool=lambda ids=None: tuple(ids),
        )


class _SelectedSeasonPublications(_AdvancingPublicationReader):
    selected_season = matchup_doubles.SEASON

    def snapshot(self, stream_keys, *, season, projection_only_keys=None, **_):
        return super().snapshot(stream_keys, season=season, projection_only_keys=projection_only_keys)


@pytest.mark.parametrize("selected", (False, True), ids=("default season", "selected season"))
def test_resolve_reads_the_pool_of_every_game_a_target_names_once_and_no_other(targets, selected):
    """With a selected season, the read is on the connection every game composes on."""

    okc_game_id, mia_game_id, idle_game_id = "0022500900", "0022500901", "0022500902"
    okc_game = _game(
        game_id=okc_game_id,
        away=(LAL, "LAL", "Los Angeles Lakers"),
        home=(OKC, "OKC", "Oklahoma City Thunder"),
    )
    mia_game = _game(
        game_id=mia_game_id,
        away=(MIA, "MIA", "Miami Heat"),
        home=(DEN, "DEN", "Denver Nuggets"),
    )
    idle_game = _game(
        game_id=idle_game_id,
        away=(1610612738, "BOS", "Boston Celtics"),
        home=(1610612756, "PHX", "Phoenix Suns"),
    )
    _create(targets, opponent="OKC", qualifiers=(CORNER_THREE,))
    _create(targets, opponent="MIA", qualifiers=(LOW_RIM,))
    _create(targets, opponent="DEN", qualifiers=(TRANSITION,))

    class Composer(_RecordedSnapshotMatchups):
        def get_matchup_from_snapshot(self, *, game_id, pool_read=None, read_scope=(None, None), **kwargs):
            self.pools = [*getattr(self, "pools", []), (pool_read.pool((game_id,)), read_scope[0])]
            return super().get_matchup_from_snapshot(
                game_id=game_id,
                publication_snapshot=kwargs["publication_snapshot"],
                injuries=kwargs["injuries"],
            )

    composer = Composer({okc_game_id: _matchup(game=okc_game), mia_game_id: _matchup(game=mia_game)})
    pools = _NamedPools()
    service = TargetResolutionService(
        targets=targets,
        slates=FakeSlate(games=[okc_game, mia_game, idle_game]),
        matchups=composer,
        publication_reader=_SelectedSeasonPublications() if selected else _AdvancingPublicationReader(),
        injuries=object(),
        settings=_resolution_settings(),
        player_pool=pools,
        engine=create_engine("sqlite://"),
    )

    service.resolve(OWNER, requested_date=SLATE_DATE)

    assert pools.reads == [(matchup_doubles.SEASON, frozenset({okc_game_id, mia_game_id}))]
    (connection,) = pools.connections
    assert sorted(composer.pools, key=str) == sorted(
        [((okc_game_id,), connection), ((mia_game_id,), connection)], key=str
    )
    assert (connection is not None) is selected


def test_resolve_reads_no_pool_when_no_target_plays(targets):
    _create(targets, opponent="OKC", qualifiers=(CORNER_THREE,))
    pools = _NamedPools()
    service = TargetResolutionService(
        targets=targets,
        slates=FakeSlate(games=[]),
        matchups=_RecordedSnapshotMatchups({}),
        publication_reader=_AdvancingPublicationReader(),
        injuries=object(),
        settings=_resolution_settings(),
        player_pool=pools,
    )

    service.resolve(OWNER, requested_date=SLATE_DATE)

    assert pools.reads == []


def test_resolve_reads_the_slates_roster_and_its_named_games_pool_once_each(targets, tmp_path, dependencies):
    """Over the stored schedule and pool: the Slate reads every game's roster, then one full
    read of the games a Target names serves their Matchups; nothing reads either again."""

    from collections import Counter

    from sqlalchemy import event as sqlalchemy_event

    from app.services.slate_service import SlateService
    from tests.routes.test_games_board import BOS, BROWN, BRUNSON, LATER, NOW, NYK, TATUM, WHITE, seed_board

    engine = create_engine(f"sqlite:///{tmp_path / 'board.sqlite3'}")
    run_migrations(engine)
    board = seed_board(engine, dependencies).service
    statements = []
    sqlalchemy_event.listen(
        engine, "before_cursor_execute", lambda *arguments: statements.append(arguments[2])
    )
    _create(targets, opponent="BOS", qualifiers=(CORNER_THREE,))
    later = _game(
        game_id=LATER,
        away=(BOS.canonical_id, "BOS", "Boston Celtics"),
        home=(NYK.canonical_id, "NYK", "New York Knicks"),
    )

    pools = []

    class Composer(_RecordedSnapshotMatchups):
        def get_matchup_from_snapshot(self, *, game_id, pool_read=None, **kwargs):
            pools.append(
                (game_id, sorted(player.canonical_player_id for player in pool_read.pool((game_id,)).players))
            )
            return super().get_matchup_from_snapshot(
                game_id=game_id,
                publication_snapshot=kwargs["publication_snapshot"],
                injuries=kwargs["injuries"],
            )

    service = TargetResolutionService(
        targets=targets,
        slates=SlateService(
            board.event_catalog, settings=board.settings, clock=lambda: NOW, player_pool=board.player_pool
        ),
        matchups=Composer({LATER: _matchup(game=later)}),
        publication_reader=_AdvancingPublicationReader(),
        injuries=object(),
        settings=_resolution_settings(),
        player_pool=board.player_pool,
    )

    body = service.resolve(OWNER, requested_date="2026-01-15")

    assert [target["game"]["game_id"] for target in body["targets"]] == [LATER]
    assert pools == [(LATER, sorted(player[0] for player in (BROWN, BRUNSON, TATUM, WHITE)))]
    reads = Counter(
        name
        for statement in statements
        for name, shape in (
            ("pool rows", "FROM latest_player_projections"),
            ("closing sets", "FROM projection_closing_sets"),
            ("events", "SELECT event_catalog.nba_game_id"),
        )
        if shape in statement
    )
    # The Slate: the day's events, then its roster's events and rows; the named game's full read.
    assert reads == {"events": 3, "pool rows": 2, "closing sets": 1}
