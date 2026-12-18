"""GET /api/games/slate ``posted_player_count``: the board's posted players per team (crf04/statsplus#565)."""

from __future__ import annotations

from datetime import timedelta

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from app.migrations import run_migrations
from app.providers.registry import dfs_provider_names
from app.services.athlete_catalog_service import AthleteCatalogReader
from app.services.event_catalog_service import EventCatalogService
from app.services.projection_archive import (
    LatestProjectionPlayerPoolReader,
    ProjectionArchive,
    ProjectionArchiveReadScope,
)
from app.services.slate_board import SlateBoardService
from app.services.slate_service import SlateService
from app.services.sportsbook_quotes import SportsbookQuoteReader
from app.services.statistic_catalog import StatisticCatalog
from tests.routes.test_games_board import (
    BOS,
    NOW,
    NYK,
    QUERY,
    SEASON,
    _event,
    _NoProvider,
    _snapshot,
    seed_board,
)


def _serve_slate(dependencies, board_service):
    dependencies.slate_service = SlateService(
        board_service.event_catalog,
        settings=board_service.settings,
        clock=lambda: NOW,
        posted_players=board_service,
    )


def _posted(client, slate_date):
    response = client.get(f"/api/games/slate?date={slate_date}")
    assert response.status_code == 200
    return [
        {side: game[side]["posted_player_count"] for side in ("away_team", "home_team")}
        for game in response.get_json()["games"]
    ]


@pytest.fixture
def board(tmp_path, dependencies):
    engine = create_engine(f"sqlite:///{tmp_path / 'board.sqlite3'}")
    run_migrations(engine)
    board = seed_board(engine, dependencies)
    _serve_slate(dependencies, board.service)
    return board


def test_each_team_counts_its_distinct_players_posted_in_any_market_by_any_source(client, board):
    # GSW @ LAL (closing set): Curry and LeBron.  BOS @ NYK: Boston's Tatum,
    # Brown and White from the pool plus Hauser and the namesake only a book
    # quotes; New York's Brunson.  The two quoted players the catalog cannot
    # place are not on the board, so they are not counted.
    assert _posted(client, "2026-01-15") == [
        {"away_team": 1, "home_team": 1},
        {"away_team": 5, "home_team": 1},
    ]


def test_a_team_without_lines_on_a_read_date_counts_zero(client, board):
    # PHX @ LAL: only Booker is posted.
    assert _posted(client, "2026-01-16") == [{"away_team": 1, "home_team": 0}]


class _Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def _one_game_board(tmp_path, dependencies, clock):
    """BOS @ NYK tipping an hour after ``NOW`` on an empty archive; returns the archive."""

    engine = create_engine(f"sqlite:///{tmp_path / 'one-game.sqlite3'}")
    run_migrations(engine)
    settings = dependencies.settings.model_copy(
        update={"nba": dependencies.settings.nba.model_copy(update={"current_season": SEASON})}
    )
    schedule = EventCatalogService(engine, nba_stats_provider=_NoProvider(), settings=settings, clock=clock)
    schedule.repository.publish(
        SEASON,
        pd.DataFrame([_event("0022500610", BOS, NYK, NOW + timedelta(hours=1))]),
        NOW - timedelta(hours=1),
    )
    board = SlateBoardService(
        event_catalog=schedule,
        player_pool=LatestProjectionPlayerPoolReader(
            engine,
            tuple(ProjectionArchiveReadScope(provider=name, query=QUERY) for name in dfs_provider_names()),
            required_providers=("dabble", "prizepicks"),
            clock=clock,
            event_reader=schedule,
        ),
        injuries=None,
        sportsbook_reader=SportsbookQuoteReader(engine),
        statistic_catalog=StatisticCatalog.load_default(),
        settings=settings,
        athlete_catalog=AthleteCatalogReader(engine),
        engine=engine,
        clock=clock,
    )
    dependencies.slate_service = SlateService(schedule, settings=settings, clock=clock, posted_players=board)
    return ProjectionArchive(engine, StatisticCatalog.load_default())


def test_the_count_is_null_when_no_line_source_was_read_for_the_date(client, tmp_path, dependencies):
    _one_game_board(tmp_path, dependencies, _Clock(NOW))

    assert _posted(client, "2026-01-15") == [{"away_team": None, "home_team": None}]


def test_a_game_read_empty_before_tip_still_counts_zero_after_it(client, tmp_path, dependencies):
    clock = _Clock(NOW)
    archive = _one_game_board(tmp_path, dependencies, clock)
    # Dabble's Complete poll posts nobody; no book quotes the game.
    archive.ingest_complete_snapshot(
        _snapshot("dabble", (), NOW - timedelta(minutes=2)),
        query=QUERY,
        accepted_at=NOW - timedelta(minutes=2),
    )
    assert _posted(client, "2026-01-15") == [{"away_team": 0, "home_team": 0}]

    tip = NOW + timedelta(hours=1)
    for provider in dfs_provider_names():
        archive.freeze_closing_projection_set(
            provider=provider, query=QUERY, canonical_game_id="0022500610", started_at=tip, created_at=tip
        )
    clock.now = tip + timedelta(minutes=30)

    assert _posted(client, "2026-01-15") == [{"away_team": 0, "home_team": 0}]


def test_a_game_frozen_without_any_poll_stays_null_after_tip(client, tmp_path, dependencies):
    clock = _Clock(NOW)
    archive = _one_game_board(tmp_path, dependencies, clock)
    tip = NOW + timedelta(hours=1)
    for provider in dfs_provider_names():
        archive.freeze_closing_projection_set(
            provider=provider, query=QUERY, canonical_game_id="0022500610", started_at=tip, created_at=tip
        )
    clock.now = tip + timedelta(minutes=30)

    assert _posted(client, "2026-01-15") == [{"away_team": None, "home_team": None}]


def _without_team_columns(body):
    for game in body["games"]:
        for side in ("away_team", "home_team"):
            game[side]["posted_player_count"] = None
    return body


def test_an_unreadable_line_source_leaves_only_the_count_null(client, board, monkeypatch):
    healthy = client.get("/api/games/slate?date=2026-01-15").get_json()

    def unreadable(*_args, **_kwargs):
        raise OperationalError("SELECT sportsbook_prop_latest", {}, Exception("connection reset"))

    monkeypatch.setattr(board.service.sportsbook_reader, "latest_quotes", unreadable)
    response = client.get("/api/games/slate?date=2026-01-15")

    assert response.status_code == 200
    assert [
        {side: game[side]["posted_player_count"] for side in ("away_team", "home_team")}
        for game in response.get_json()["games"]
    ] == [{"away_team": None, "home_team": None}, {"away_team": None, "home_team": None}]
    assert response.get_json() == _without_team_columns(healthy)


def test_a_line_source_statement_timeout_stays_a_503(client, board, monkeypatch):
    class QueryCanceled(Exception):
        pgcode = "57014"

    def cancelled(*_args, **_kwargs):
        raise OperationalError("SELECT sportsbook_prop_latest", {}, QueryCanceled())

    monkeypatch.setattr(board.service.sportsbook_reader, "latest_quotes", cancelled)
    response = client.get("/api/games/slate?date=2026-01-15")

    assert response.status_code == 503
    assert response.get_json()["error"]["code"] == "query_timeout"
