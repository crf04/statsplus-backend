"""GET /api/games/board: every posted line for one market across a slate (crf04/statsplus#373)."""

from __future__ import annotations

import dataclasses
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
from sqlalchemy import create_engine, insert, text
from sqlalchemy import event as sqlalchemy_event

from app.domain.statistics import MatchState, ScoringPeriod, StatisticMatch
from app.migrations import run_migrations
from app.models.athlete_catalog import AthleteCatalog
from app.providers.dfs import (
    AthleteEvidence,
    CoverageEvidence,
    EventEvidence,
    MarketStatus,
    MarketThreshold,
    MarketVariant,
    NBAMarketQuery,
    PlayerProjectionMarket,
    ProviderSnapshot,
    Selection,
    SelectionDirection,
    SnapshotStatus,
    StatisticEvidence,
    TeamEvidence,
)
from app.providers.nba_injury_report import InjuryEntryEvidence, InjuryProviderSnapshot
from app.providers.registry import dfs_provider_names
from app.services.athlete_catalog_service import AthleteCatalogReader
from app.services.event_catalog_service import EventCatalogService
from app.services.injury_snapshot_repository import InjurySnapshotRepository
from app.services.matchup_injuries import MatchupInjuryService
from app.services.projection_archive import (
    LatestProjectionPlayerPoolReader,
    ProjectionArchive,
    ProjectionArchiveReadScope,
)
from app.services.slate_board import SlateBoardService
from app.services.sportsbook_quotes import ResolvedQuote, SportsbookQuoteReader, SportsbookQuoteStore
from app.services.statistic_catalog import StatisticCatalog

SEASON = "2025-26"
QUERY = NBAMarketQuery(season=SEASON)
NOW = datetime(2026, 1, 16, 0, 0, tzinfo=UTC)
#: Tipped 30 minutes ago: its pool is the closing set frozen at the tip.
STARTED = "0022500601"
STARTED_TIP = NOW - timedelta(minutes=30)
#: Tips in 30 minutes: its pool is the live one.
LATER = "0022500602"
LATER_TIP = NOW + timedelta(minutes=30)
#: The next ET date's game, never on the 2026-01-15 board.
TOMORROW = "0022500603"

GSW = TeamEvidence(canonical_id=1610612744, abbreviation="GSW")
LAL = TeamEvidence(canonical_id=1610612747, abbreviation="LAL")
BOS = TeamEvidence(canonical_id=1610612738, abbreviation="BOS")
NYK = TeamEvidence(canonical_id=1610612752, abbreviation="NYK")
PHX = TeamEvidence(canonical_id=1610612756, abbreviation="PHX")
CURRY = (201939, "Stephen Curry", GSW, STARTED)
LEBRON = (2544, "LeBron James", LAL, STARTED)
TATUM = (1628369, "Jayson Tatum", BOS, LATER)
BRUNSON = (1628973, "Jalen Brunson", NYK, LATER)
#: Boston's other two posted players; their ids run in a different order from their names.
BROWN = (1627759, "Jaylen Brown", BOS, LATER)
WHITE = (1628401, "Derrick White", BOS, LATER)
BOOKER = (1626164, "Devin Booker", PHX, TOMORROW)
#: Outside the Player Pool: only a book quotes them.  The namesake shares Brown's name and team
#: with a lower id, so only the player id orders the two.
HAUSER = (1630573, "Sam Hauser", BOS, LATER)
NAMESAKE = (1626000, "Jaylen Brown", BOS, LATER)
#: Quoted by a book, but missing from the athlete catalog or listed there without a team, so the
#: board cannot place him.
UNCATALOGUED = (1641999, "Unlisted Rookie", NYK, LATER)
TEAMLESS = (1641998, "Teamless Signing", NYK, LATER)


class _NoProvider:
    def __getattr__(self, name):
        raise AssertionError(f"the board reached a provider: {name}")


def _event(game_id, away, home, tip):
    return {
        "nba_game_id": game_id,
        "season": SEASON,
        "home_team_id": home.canonical_id,
        "home_team_name": home.abbreviation,
        "home_team_tricode": home.abbreviation,
        "away_team_id": away.canonical_id,
        "away_team_name": away.abbreviation,
        "away_team_tricode": away.abbreviation,
        "scheduled_at": tip,
        "status_text": "Scheduled",
        "status_code": 1,
        "postponed_status": None,
        "postponement_evidence": None,
        "classification": "Regular Season",
    }


def _market(
    catalog,
    provider,
    player,
    statistic_id,
    threshold,
    prices=(-110, None),
    *,
    variant=MarketVariant.STANDARD,
    status=MarketStatus.AVAILABLE,
    period=ScoringPeriod.FULL_GAME,
):
    player_id, name, team, game_id = player
    statistic = catalog.by_id[statistic_id]
    evidence = StatisticEvidence(provider_id=statistic_id, canonical_id=statistic.id)
    over, under = prices
    standard = variant is MarketVariant.STANDARD and status is MarketStatus.AVAILABLE
    suffix = "" if standard and period is ScoringPeriod.FULL_GAME else f"-{threshold}-{period.value}"
    return PlayerProjectionMarket(
        provider=provider,
        market_id=f"{provider}-{player_id}-{game_id}-{statistic_id}{suffix}",
        athlete=AthleteEvidence(canonical_id=player_id, name=name, team=team),
        event=EventEvidence(canonical_id=game_id),
        team=team,
        statistic=evidence,
        statistic_match=StatisticMatch(
            state=MatchState.CANONICAL,
            evidence=evidence,
            scoring_period=period,
            canonical=statistic,
            provider=provider,
        ),
        threshold=MarketThreshold(threshold, "count"),
        status=status,
        variant=variant,
        scoring_period=period,
        selections=tuple(
            Selection(selection_id=f"{direction.value}", direction=direction, american_price=price)
            for direction, price in ((SelectionDirection.HIGHER, over), (SelectionDirection.LOWER, under))
            if price is not None
        ),
    )


def _snapshot(provider, markets, retrieved_at):
    return ProviderSnapshot(
        provider=provider,
        status=SnapshotStatus.COMPLETE,
        markets=tuple(markets),
        coverage=CoverageEvidence(
            fetched_count=len(markets),
            eligible_count=len(markets),
            normalized_count=len(markets),
            expected_total=len(markets),
        ),
        retrieved_at=retrieved_at,
    )


def _quote(player, book, line, over, under, *, category="PTS", stamp=NOW - timedelta(minutes=3)):
    return ResolvedQuote(player[0], category, book, line, over, under, stamp)


def _injuries(engine, events):
    class RecordedReport:
        def get_snapshot(self):
            return InjuryProviderSnapshot(
                raw_payload=[],
                entries=tuple(
                    InjuryEntryEvidence(
                        f"nba_official:{player[0]}",
                        str(player[0]),
                        player[1],
                        player[2].abbreviation,
                        status,
                        status,
                        "Left ankle soreness",
                        "https://ak-static.cms.nba.com/referee/injury/Injury-Report_2026-01-15_06_30PM.pdf",
                        game_date="2026-01-15",
                        matchup=matchup,
                    )
                    for player, status, matchup in (
                        (BRUNSON, "Out", "BOS@NYK"),
                        (TATUM, "Questionable", "BOS@NYK"),
                        (HAUSER, "Probable", "BOS@NYK"),
                        (LEBRON, "Available", "GSW@LAL"),
                    )
                ),
                retrieved_at=NOW - timedelta(minutes=40),
            )

    service = MatchupInjuryService(
        provider=RecordedReport(),
        snapshot_repository=InjurySnapshotRepository(engine),
        athlete_catalog=SimpleNamespace(
            get_catalog=lambda season, active_only=False: [
                {
                    "player_id": player[0],
                    "display_name": player[1],
                    "team_abbreviation": player[2].abbreviation,
                }
                for player in (CURRY, LEBRON, TATUM, BRUNSON, HAUSER)
            ]
        ),
        enabled=True,
        clock=lambda: NOW,
    )
    service.refresh_report(events=events, season=SEASON)
    return service


def seed_board(engine, dependencies):
    """A 2026-01-15 slate on ``engine``: GSW @ LAL tipped 30 minutes ago, BOS @ NYK tips in 30."""

    catalog = StatisticCatalog.load_default()
    settings = dependencies.settings.model_copy(
        update={"nba": dependencies.settings.nba.model_copy(update={"current_season": SEASON})}
    )
    schedule = EventCatalogService(
        engine, nba_stats_provider=_NoProvider(), settings=settings, clock=lambda: NOW
    )
    schedule.repository.publish(
        SEASON,
        pd.DataFrame(
            [
                _event(STARTED, GSW, LAL, STARTED_TIP),
                _event(LATER, BOS, NYK, LATER_TIP),
                _event(TOMORROW, PHX, LAL, NOW + timedelta(days=1)),
            ]
        ),
        NOW - timedelta(hours=1),
    )
    archive = ProjectionArchive(engine, catalog)
    pre_tip = STARTED_TIP - timedelta(minutes=10)
    archive.ingest_complete_snapshot(
        _snapshot(
            "dabble",
            (
                _market(catalog, "dabble", CURRY, "points", "29.5", (-122, -104)),
                _market(catalog, "dabble", CURRY, "three_pointers_attempted", "11.5", (-118, -108)),
                _market(catalog, "dabble", LEBRON, "points", "24.5", (-115, -111)),
            ),
            pre_tip,
        ),
        query=QUERY,
        accepted_at=pre_tip,
    )
    archive.freeze_closing_projection_set(
        provider="dabble",
        query=QUERY,
        canonical_game_id=STARTED,
        started_at=STARTED_TIP,
        created_at=STARTED_TIP,
    )
    # After the tip Dabble moves Curry's line; the started game still reads its closing set.
    archive.ingest_complete_snapshot(
        _snapshot(
            "dabble",
            (
                _market(catalog, "dabble", CURRY, "points", "31.5", (-130, 100)),
                _market(catalog, "dabble", TATUM, "points", "27.5", (-122, -104)),
                _market(catalog, "dabble", TATUM, "three_pointers_attempted", "8.5", (-125, None)),
                _market(catalog, "dabble", BRUNSON, "points", "26.5", (-120, -106)),
                _market(catalog, "dabble", BROWN, "points", "23.5", (-115, -105)),
                _market(catalog, "dabble", WHITE, "points", "15.5", (-110, -110)),
                _market(catalog, "dabble", BOOKER, "points", "25.5", (-120, -106)),
            ),
            NOW - timedelta(minutes=2),
        ),
        query=QUERY,
        accepted_at=NOW - timedelta(minutes=2),
    )
    # PrizePicks last polled 20 minutes ago: past the 15-minute live window, so stale-served.
    archive.ingest_complete_snapshot(
        _snapshot(
            "prizepicks",
            (
                _market(catalog, "prizepicks", TATUM, "points", "28.5"),
                _market(catalog, "prizepicks", BRUNSON, "points", "26.5"),
            ),
            NOW - timedelta(minutes=20),
        ),
        query=QUERY,
        accepted_at=NOW - timedelta(minutes=20),
    )
    store = SportsbookQuoteStore(engine)
    for game_id, quotes, closing in (
        (
            STARTED,
            [_quote(CURRY, "draftkings", 29.5, -115, -105, stamp=STARTED_TIP - timedelta(minutes=1))],
            True,
        ),
        (
            LATER,
            [
                _quote(TATUM, "draftkings", 27.5, -128, 100),
                _quote(TATUM, "fanduel", 28.5, -105, -115, stamp=NOW - timedelta(minutes=6)),
                _quote(TATUM, "draftkings", 3.5, -140, 110, category="3PM"),
                _quote(HAUSER, "draftkings", 9.5, -115, -105),
                _quote(NAMESAKE, "fanduel", 12.5, -110, -110, stamp=NOW - timedelta(minutes=8)),
                _quote(UNCATALOGUED, "draftkings", 6.5, -120, -110),
                _quote(TEAMLESS, "draftkings", 4.5, -115, -105),
            ],
            False,
        ),
        (TOMORROW, [_quote(BOOKER, "betmgm", 25.5, -110, -110)], False),
    ):
        store.record_poll(
            odds_event_id=f"odds-{game_id}",
            game_id=game_id,
            started_at=NOW - timedelta(minutes=3),
            completed_at=NOW - timedelta(minutes=3),
            cost=1,
            remaining=100,
            is_closing=closing,
            quotes=quotes,
        )
    with engine.begin() as connection:
        connection.execute(
            insert(AthleteCatalog.__table__),
            [
                {
                    "season": SEASON,
                    "player_id": player_id,
                    "display_name": name,
                    "roster_status": "Active",
                    "is_active": True,
                    "is_active_for_season": True,
                    "team_id": team.canonical_id,
                    "team_name": team.abbreviation,
                    "team_abbreviation": team.abbreviation,
                    "published_at": NOW - timedelta(days=1),
                }
                for player_id, name, team, _game in (
                    CURRY,
                    LEBRON,
                    TATUM,
                    BRUNSON,
                    BROWN,
                    WHITE,
                    BOOKER,
                    HAUSER,
                    NAMESAKE,
                )
            ]
            + [
                {
                    "season": SEASON,
                    "player_id": TEAMLESS[0],
                    "display_name": TEAMLESS[1],
                    "roster_status": "Inactive",
                    "is_active": True,
                    "is_active_for_season": False,
                    "team_id": None,
                    "team_name": None,
                    "team_abbreviation": None,
                    "published_at": NOW - timedelta(days=1),
                }
            ],
        )
    events = schedule.get_events_by_ids(SEASON, (STARTED, LATER))
    pool = LatestProjectionPlayerPoolReader(
        engine,
        tuple(
            ProjectionArchiveReadScope(provider=provider, query=QUERY) for provider in dfs_provider_names()
        ),
        required_providers=("dabble", "prizepicks"),
        clock=lambda: NOW,
        event_reader=schedule,
    )
    dependencies.slate_board_service = SlateBoardService(
        event_catalog=schedule,
        player_pool=pool,
        injuries=_injuries(engine, events),
        sportsbook_reader=SportsbookQuoteReader(engine),
        statistic_catalog=catalog,
        settings=settings,
        athlete_catalog=AthleteCatalogReader(engine),
        engine=engine,
        clock=lambda: NOW,
    )
    return SimpleNamespace(engine=engine, service=dependencies.slate_board_service)


@pytest.fixture
def board(tmp_path, dependencies):
    engine = create_engine(f"sqlite:///{tmp_path / 'board.sqlite3'}")
    run_migrations(engine)
    return seed_board(engine, dependencies)


GAMES = [
    {"game_id": STARTED, "label": "GSW @ LAL", "tip": "2026-01-15T23:30:00Z", "status": "live"},
    {"game_id": LATER, "label": "BOS @ NYK", "tip": "2026-01-16T00:30:00Z", "status": "scheduled"},
]
SOURCES = [
    {"source": "dabble", "kind": "provider", "status": "fresh", "retrieved_at": "2026-01-15T23:58:00Z"},
    {
        "source": "prizepicks",
        "kind": "provider",
        "status": "stale-served",
        "retrieved_at": "2026-01-15T23:40:00Z",
    },
    {"source": "draftkings", "kind": "sportsbook", "status": "fresh", "retrieved_at": "2026-01-15T23:57:00Z"},
    {"source": "fanduel", "kind": "sportsbook", "status": "fresh", "retrieved_at": "2026-01-15T23:54:00Z"},
]


def _get(client, query):
    response = client.get(f"/api/games/board?{query}")
    return response.status_code, response.get_json()


def test_the_index_lists_each_posted_market_with_its_players_and_sources(board, client):
    assert _get(client, "date=2026-01-15") == (
        200,
        {
            "date": "2026-01-15",
            "season": SEASON,
            "games": GAMES,
            "sources": SOURCES,
            "markets": [
                {
                    "market": "PTS",
                    "players": 8,
                    "book_only_unnamed": 2,
                    "sources": ["dabble", "prizepicks", "draftkings", "fanduel"],
                },
                {"market": "3PM", "players": 1, "book_only_unnamed": 0, "sources": ["draftkings"]},
                {"market": "FG3A", "players": 2, "book_only_unnamed": 0, "sources": ["dabble"]},
            ],
        },
    )


def test_the_index_counts_players_only_a_book_quotes(board, client):
    status, body = _get(client, "date=2026-01-15&sources=fanduel")

    assert status == 200
    assert body["markets"] == [
        {"market": "PTS", "players": 2, "book_only_unnamed": 0, "sources": ["fanduel"]}
    ]


CURRY_PTS = {
    "player_id": 201939,
    "name": "Stephen Curry",
    "team": "GSW",
    "injury_status": None,
    "lines": {"dabble": 29.5},
    "line_prices": {"dabble": {"over": -122, "under": -104}},
    "line_labels": {},
    "book_lines": {
        "as_of": "2026-01-15T23:29:00Z",
        "closing": True,
        "books": [
            {
                "book": "draftkings",
                "line": 29.5,
                "over": -115,
                "under": -105,
                "updated_at": "2026-01-15T23:29:00Z",
                "stale": False,
            }
        ],
    },
}
LEBRON_PTS = {
    "player_id": 2544,
    "name": "LeBron James",
    "team": "LAL",
    "injury_status": None,
    "lines": {"dabble": 24.5},
    "line_prices": {"dabble": {"over": -115, "under": -111}},
    "line_labels": {},
    "book_lines": None,
}
TATUM_PTS = {
    "player_id": 1628369,
    "name": "Jayson Tatum",
    "team": "BOS",
    "injury_status": "Questionable",
    "lines": {"dabble": 27.5, "prizepicks": 28.5},
    "line_prices": {"dabble": {"over": -122, "under": -104}},
    "line_labels": {"prizepicks": "line-only"},
    "book_lines": {
        "as_of": "2026-01-15T23:57:00Z",
        "closing": False,
        "books": [
            {
                "book": "draftkings",
                "line": 27.5,
                "over": -128,
                "under": 100,
                "updated_at": "2026-01-15T23:57:00Z",
                "stale": False,
            },
            {
                "book": "fanduel",
                "line": 28.5,
                "over": -105,
                "under": -115,
                "updated_at": "2026-01-15T23:54:00Z",
                "stale": False,
            },
        ],
    },
}
BROWN_PTS = {
    "player_id": 1627759,
    "name": "Jaylen Brown",
    "team": "BOS",
    "injury_status": None,
    "lines": {"dabble": 23.5},
    "line_prices": {"dabble": {"over": -115, "under": -105}},
    "line_labels": {},
    "book_lines": None,
}
WHITE_PTS = {
    "player_id": 1628401,
    "name": "Derrick White",
    "team": "BOS",
    "injury_status": None,
    "lines": {"dabble": 15.5},
    "line_prices": {"dabble": {"over": -110, "under": -110}},
    "line_labels": {},
    "book_lines": None,
}
HAUSER_PTS = {
    "player_id": 1630573,
    "name": "Sam Hauser",
    "team": "BOS",
    "injury_status": "Probable",
    "lines": {},
    "line_prices": {},
    "line_labels": {},
    "book_lines": {
        "as_of": "2026-01-15T23:57:00Z",
        "closing": False,
        "books": [
            {
                "book": "draftkings",
                "line": 9.5,
                "over": -115,
                "under": -105,
                "updated_at": "2026-01-15T23:57:00Z",
                "stale": False,
            }
        ],
    },
}
NAMESAKE_PTS = {
    "player_id": 1626000,
    "name": "Jaylen Brown",
    "team": "BOS",
    "injury_status": None,
    "lines": {},
    "line_prices": {},
    "line_labels": {},
    "book_lines": {
        "as_of": "2026-01-15T23:52:00Z",
        "closing": False,
        "books": [
            {
                "book": "fanduel",
                "line": 12.5,
                "over": -110,
                "under": -110,
                "updated_at": "2026-01-15T23:52:00Z",
                "stale": False,
            }
        ],
    },
}
BRUNSON_PTS = {
    "player_id": 1628973,
    "name": "Jalen Brunson",
    "team": "NYK",
    "injury_status": "Out",
    "lines": {"dabble": 26.5, "prizepicks": 26.5},
    "line_prices": {"dabble": {"over": -120, "under": -106}},
    "line_labels": {"prizepicks": "line-only"},
    "book_lines": None,
}


def _games(*players_by_game):
    return [{**game, "players": players} for game, players in zip(GAMES, players_by_game, strict=True)]


LATER_PTS = [WHITE_PTS, NAMESAKE_PTS, BROWN_PTS, TATUM_PTS, HAUSER_PTS, BRUNSON_PTS]


def test_a_sportsbook_market_carries_every_provider_and_book_per_game(board, client):
    assert _get(client, "date=2026-01-15&market=PTS") == (
        200,
        {
            "date": "2026-01-15",
            "season": SEASON,
            "games": _games([CURRY_PTS, LEBRON_PTS], LATER_PTS),
            "sources": SOURCES,
            "players_total": 8,
            "omitted": {"book_only_unnamed": 2},
        },
    )


def _book_source_and_rows(client, query):
    status, body = _get(client, query)
    assert status == 200
    books = [source for source in body["sources"] if source["kind"] == "sportsbook"]
    rows = [
        (player["name"], book["book"], book["stale"])
        for game in body["games"]
        for player in game.get("players", [])
        for book in (player["book_lines"] or {"books": []})["books"]
    ]
    return books, rows


def test_a_book_read_over_an_hour_before_tip_is_stale_served_and_its_row_stale(board, client):
    # BetMGM was read at 23:57 for tomorrow's PHX @ LAL; the board reads it 60, then 61, minutes later.
    board.service._clock = lambda: NOW + timedelta(minutes=57)
    assert _book_source_and_rows(client, "date=2026-01-16&market=PTS") == (
        [
            {
                "source": "betmgm",
                "kind": "sportsbook",
                "status": "fresh",
                "retrieved_at": "2026-01-15T23:57:00Z",
            }
        ],
        [("Devin Booker", "betmgm", False)],
    )

    board.service._clock = lambda: NOW + timedelta(minutes=58)
    assert _book_source_and_rows(client, "date=2026-01-16&market=PTS") == (
        [
            {
                "source": "betmgm",
                "kind": "sportsbook",
                "status": "stale-served",
                "retrieved_at": "2026-01-15T23:57:00Z",
            }
        ],
        [("Devin Booker", "betmgm", True)],
    )


def test_a_book_whose_every_quoted_game_has_started_is_closing_and_never_stale(board, client):
    # DraftKings' closing quote for GSW @ LAL was read at 23:29; two hours later it is still a closing line.
    board.service._clock = lambda: NOW + timedelta(hours=2)

    assert _book_source_and_rows(client, f"date=2026-01-15&market=PTS&game={STARTED}") == (
        [
            {
                "source": "draftkings",
                "kind": "sportsbook",
                "status": "closing",
                "retrieved_at": "2026-01-15T23:29:00Z",
            }
        ],
        [("Stephen Curry", "draftkings", False)],
    )


def test_a_book_is_judged_on_its_quotes_for_games_not_yet_started(board, client):
    # A late DEN @ MIA game whose DraftKings quote was read at 22:20.  At 00:40 BOS @ NYK has
    # started, so its newer 23:57 quote is a closing line and the late game's speaks for the book.
    late = "0022500604"
    den = TeamEvidence(canonical_id=1610612743, abbreviation="DEN")
    mia = TeamEvidence(canonical_id=1610612748, abbreviation="MIA")
    board.service.event_catalog.repository.publish(
        SEASON,
        pd.DataFrame(
            [
                _event(STARTED, GSW, LAL, STARTED_TIP),
                _event(LATER, BOS, NYK, LATER_TIP),
                _event(TOMORROW, PHX, LAL, NOW + timedelta(days=1)),
                _event(late, den, mia, NOW + timedelta(hours=4)),
            ]
        ),
        NOW,
    )
    SportsbookQuoteStore(board.engine).record_poll(
        odds_event_id="odds-late",
        game_id=late,
        started_at=NOW - timedelta(minutes=100),
        completed_at=NOW - timedelta(minutes=100),
        cost=1,
        remaining=100,
        is_closing=False,
        quotes=[_quote(HAUSER, "draftkings", 9.5, -115, -105, stamp=NOW - timedelta(minutes=100))],
    )
    board.service._clock = lambda: NOW + timedelta(minutes=40)

    books, _rows = _book_source_and_rows(client, "date=2026-01-15&sources=draftkings")

    assert books == [
        {
            "source": "draftkings",
            "kind": "sportsbook",
            "status": "stale-served",
            "retrieved_at": "2026-01-15T22:20:00Z",
        }
    ]


def test_each_unpriced_line_is_labelled_line_only_alternate_or_unpriced(board, client):
    # Novig posts Tatum's 9.5 and Brown's 30.5 with one side bid, so neither has a price.  The same
    # poll priced Tatum at 27.5.  None of Brown's priced lines is another number for this market in
    # this poll: 22.5 is tomorrow's game, 25.5 is suspended, 30.5 is his own number, 15.5 is the
    # first half, 8.5 is rebounds, and 24.5 was an earlier poll's.
    catalog = StatisticCatalog.load_default()
    brown_tomorrow = (BROWN[0], BROWN[1], BOS, TOMORROW)
    archive = ProjectionArchive(board.engine, catalog)
    archive.ingest_complete_snapshot(
        _snapshot(
            "novig",
            (_market(catalog, "novig", BROWN, "points", "24.5", (-110, -110)),),
            NOW - timedelta(minutes=5),
        ),
        query=QUERY,
        accepted_at=NOW - timedelta(minutes=5),
    )
    archive.ingest_complete_snapshot(
        _snapshot(
            "novig",
            (
                _market(catalog, "novig", TATUM, "points", "9.5", (-110, None)),
                _market(
                    catalog, "novig", TATUM, "points", "27.5", (-115, -105), variant=MarketVariant.ALTERNATE
                ),
                _market(catalog, "novig", BROWN, "points", "30.5", (-110, None)),
                _market(catalog, "novig", brown_tomorrow, "points", "22.5", (-115, -105)),
                _market(
                    catalog, "novig", BROWN, "points", "25.5", (-115, -105), status=MarketStatus.SUSPENDED
                ),
                _market(
                    catalog, "novig", BROWN, "points", "30.5", (-115, -105), variant=MarketVariant.ALTERNATE
                ),
                _market(
                    catalog, "novig", BROWN, "points", "15.5", (-115, -105), period=ScoringPeriod.FIRST_HALF
                ),
                _market(catalog, "novig", BROWN, "rebounds", "8.5", (-115, -105)),
                _market(catalog, "novig", WHITE, "points", "15.5", (-110, -110)),
            ),
            NOW - timedelta(minutes=1),
        ),
        query=QUERY,
        accepted_at=NOW - timedelta(minutes=1),
    )

    status, body = _get(client, f"date=2026-01-15&market=PTS&game={LATER}&sources=dabble,novig,prizepicks")

    assert status == 200
    assert {
        player["name"]: (player["lines"], player["line_labels"])
        for player in body["games"][0]["players"]
        if player["lines"]
    } == {
        "Derrick White": ({"dabble": 15.5, "novig": 15.5}, {}),
        "Jaylen Brown": ({"dabble": 23.5, "novig": 30.5}, {"novig": "unpriced"}),
        "Jayson Tatum": (
            {"dabble": 27.5, "novig": 9.5, "prizepicks": 28.5},
            {"novig": "alternate", "prizepicks": "line-only"},
        ),
        "Jalen Brunson": ({"dabble": 26.5, "prizepicks": 26.5}, {"prizepicks": "line-only"}),
    }


def test_a_line_a_mapping_replay_moves_is_still_judged_against_its_own_poll(board, client):
    # Novig's unpriced 9.5 was first mapped to assists; a replay moves it to points, a market the
    # same poll priced at 27.5, so it is an alternate though the replay wrote it in a new generation.
    catalog = StatisticCatalog.load_default()
    archive = ProjectionArchive(board.engine, catalog)
    archive.ingest_complete_snapshot(
        _snapshot(
            "novig",
            (
                _market(catalog, "novig", TATUM, "assists", "9.5", (-110, None)),
                _market(
                    catalog, "novig", TATUM, "points", "27.5", (-115, -105), variant=MarketVariant.ALTERNATE
                ),
            ),
            NOW - timedelta(minutes=1),
        ),
        query=QUERY,
        accepted_at=NOW - timedelta(minutes=1),
    )
    archive.replay_statistic_mapping(
        provider="novig",
        provider_statistic_id="assists",
        canonical_statistic_id="points",
        replayed_at=NOW - timedelta(seconds=30),
    )

    status, body = _get(client, f"date=2026-01-15&market=PTS&game={LATER}&sources=novig")

    assert status == 200
    assert [
        (player["name"], player["lines"], player["line_labels"]) for player in body["games"][0]["players"]
    ] == [("Jayson Tatum", {"novig": 9.5}, {"novig": "alternate"})]


def test_a_priced_line_a_replay_moved_to_another_market_no_longer_counts(board, client):
    # The poll priced 27.5 as points and posted 9.5 unpriced as assists.  A replay moves the 27.5 to
    # rebounds, a second moves the 9.5 to points: points then has no priced line in the poll.
    catalog = StatisticCatalog.load_default()
    archive = ProjectionArchive(board.engine, catalog)
    archive.ingest_complete_snapshot(
        _snapshot(
            "novig",
            (
                _market(catalog, "novig", TATUM, "assists", "9.5", (-110, None)),
                _market(
                    catalog, "novig", TATUM, "points", "27.5", (-115, -105), variant=MarketVariant.ALTERNATE
                ),
            ),
            NOW - timedelta(minutes=1),
        ),
        query=QUERY,
        accepted_at=NOW - timedelta(minutes=1),
    )
    for moved, to, at in (("points", "rebounds", 40), ("assists", "points", 30)):
        archive.replay_statistic_mapping(
            provider="novig",
            provider_statistic_id=moved,
            canonical_statistic_id=to,
            replayed_at=NOW - timedelta(seconds=at),
        )

    status, body = _get(client, f"date=2026-01-15&market=PTS&game={LATER}&sources=novig")

    assert status == 200
    assert [
        (player["name"], player["lines"], player["line_labels"]) for player in body["games"][0]["players"]
    ] == [("Jayson Tatum", {"novig": 9.5}, {"novig": "unpriced"})]


def test_a_priced_line_a_replay_moved_to_another_player_no_longer_counts(board, client):
    # The poll priced Tatum's points at 27.5 under one Novig athlete id and posted his 9.5 unpriced as
    # assists under another.  A replay gives the first id to Brown, a second moves the 9.5 to points:
    # Tatum's points then have no priced line in the poll.
    catalog = StatisticCatalog.load_default()
    archive = ProjectionArchive(board.engine, catalog)
    unpriced = _market(catalog, "novig", TATUM, "assists", "9.5", (-110, None))
    priced = _market(catalog, "novig", TATUM, "points", "27.5", (-115, -105), variant=MarketVariant.ALTERNATE)
    archive.ingest_complete_snapshot(
        _snapshot(
            "novig",
            (
                dataclasses.replace(
                    unpriced, athlete=dataclasses.replace(unpriced.athlete, provider_id="tatum-a")
                ),
                dataclasses.replace(
                    priced, athlete=dataclasses.replace(priced.athlete, provider_id="tatum-b")
                ),
            ),
            NOW - timedelta(minutes=1),
        ),
        query=QUERY,
        accepted_at=NOW - timedelta(minutes=1),
    )
    archive.replay_athlete_mapping(
        provider="novig",
        provider_athlete_id="tatum-b",
        canonical_player_id=BROWN[0],
        canonical_player_name=BROWN[1],
        canonical_team_id=BOS.canonical_id,
        replayed_at=NOW - timedelta(seconds=40),
    )
    archive.replay_statistic_mapping(
        provider="novig",
        provider_statistic_id="assists",
        canonical_statistic_id="points",
        replayed_at=NOW - timedelta(seconds=30),
    )

    status, body = _get(client, f"date=2026-01-15&market=PTS&game={LATER}&sources=novig")

    assert status == 200
    assert [
        (player["name"], player["lines"], player["line_labels"])
        for player in body["games"][0]["players"]
        if player["name"] == "Jayson Tatum"
    ] == [("Jayson Tatum", {"novig": 9.5}, {"novig": "unpriced"})]


def _ingest_before_the_tip(board, provider, markets, *, freeze):
    catalog = StatisticCatalog.load_default()
    archive = ProjectionArchive(board.engine, catalog)
    pre_tip = STARTED_TIP - timedelta(minutes=10)
    archive.ingest_complete_snapshot(
        _snapshot(provider, markets(catalog), pre_tip), query=QUERY, accepted_at=pre_tip
    )
    if freeze:
        archive.freeze_closing_projection_set(
            provider=provider,
            query=QUERY,
            canonical_game_id=STARTED,
            started_at=STARTED_TIP,
            created_at=STARTED_TIP,
        )


def _curry_and_lebron(catalog, provider):
    return (
        _market(catalog, provider, CURRY, "points", "9.5", (-110, None)),
        _market(catalog, provider, CURRY, "points", "29.5", (-115, -105), variant=MarketVariant.ALTERNATE),
        _market(catalog, provider, LEBRON, "points", "30.5", (-110, None)),
    )


def test_a_started_games_closing_set_labels_its_unpriced_lines(board, client):
    _ingest_before_the_tip(board, "novig", lambda catalog: _curry_and_lebron(catalog, "novig"), freeze=True)

    status, body = _get(client, "date=2026-01-15&market=PTS&sources=novig")

    assert status == 200
    assert {
        player["name"]: (player["lines"], player["line_labels"]) for player in body["games"][0]["players"]
    } == {
        "Stephen Curry": ({"novig": 9.5}, {"novig": "alternate"}),
        "LeBron James": ({"novig": 30.5}, {"novig": "unpriced"}),
    }


@pytest.mark.parametrize("freeze", [True, False])
def test_a_started_games_own_pool_labels_its_unpriced_lines_from_a_set_or_a_replay(board, freeze):
    _ingest_before_the_tip(
        board, "polymarket", lambda catalog: _curry_and_lebron(catalog, "polymarket"), freeze=freeze
    )

    pool = board.service.player_pool.get_started_pool_for_game(season=SEASON, game_id=STARTED)

    assert {
        player.name: (player.lines.get("polymarket"), player.priced_other_lines)
        for player in pool.players
        if "polymarket" in player.lines
    } == {
        "Stephen Curry": ({"PTS": 9.5}, {"polymarket": ("PTS",)}),
        "LeBron James": ({"PTS": 30.5}, {}),
    }


def test_a_player_only_a_book_quotes_has_book_columns_and_a_catalog_name(board, client):
    status, body = _get(client, "date=2026-01-15&market=PTS&team=BOS")

    assert status == 200
    assert body["games"] == [{**GAMES[1], "players": LATER_PTS[:5]}]
    assert body["players_total"] == 5
    # The two the catalog cannot name are quoted in Boston's game, so the team filter keeps them.
    assert body["omitted"] == {"book_only_unnamed": 2}


def test_a_book_quoted_player_the_catalog_lacks_or_lists_without_a_team_is_counted_not_listed(board, client):
    assert _get(client, f"date=2026-01-15&market=PTS&game={LATER}") == (
        200,
        {
            "date": "2026-01-15",
            "season": SEASON,
            "games": [{**GAMES[1], "players": LATER_PTS}],
            "sources": SOURCES,
            "players_total": 6,
            "omitted": {"book_only_unnamed": 2},
        },
    )


@pytest.mark.parametrize(
    ("filters", "omitted", "index"),
    [
        # Only DraftKings quotes the two unnamed players, and only in BOS @ NYK.
        ("sources=draftkings", 2, [("PTS", 2), ("3PM", 0)]),
        ("sources=fanduel", 0, [("PTS", 0)]),
        (f"game={STARTED}", 0, [("PTS", 0), ("FG3A", 0)]),
    ],
)
def test_the_uncounted_players_pass_the_same_source_and_game_filters(board, client, filters, omitted, index):
    _status, market = _get(client, f"date=2026-01-15&market=PTS&{filters}")
    _status, markets = _get(client, f"date=2026-01-15&{filters}")

    assert market["omitted"] == {"book_only_unnamed": omitted}
    assert [(entry["market"], entry["book_only_unnamed"]) for entry in markets["markets"]] == index


def test_players_are_ordered_by_team_then_name_then_player_id(board, client):
    status, body = _get(client, f"date=2026-01-15&market=PTS&game={LATER}")

    assert status == 200
    assert [(row["team"], row["name"], row["player_id"]) for row in body["games"][0]["players"]] == [
        ("BOS", "Derrick White", 1628401),
        ("BOS", "Jaylen Brown", 1626000),
        ("BOS", "Jaylen Brown", 1627759),
        ("BOS", "Jayson Tatum", 1628369),
        ("BOS", "Sam Hauser", 1630573),
        ("NYK", "Jalen Brunson", 1628973),
    ]


def test_games_are_ordered_by_tip_then_label(board, client):
    # Tips with BOS @ NYK and has the lower game id, so only the label puts it second.
    board.service.event_catalog.repository.publish(
        SEASON,
        pd.DataFrame(
            [
                _event(
                    "0022500600",
                    TeamEvidence(canonical_id=1610612748, abbreviation="MIA"),
                    TeamEvidence(canonical_id=1610612753, abbreviation="ORL"),
                    LATER_TIP,
                )
            ]
        ),
        NOW - timedelta(hours=1),
    )

    status, body = _get(client, "date=2026-01-15")

    assert status == 200
    assert [(game["tip"], game["label"]) for game in body["games"]] == [
        ("2026-01-15T23:30:00Z", "GSW @ LAL"),
        ("2026-01-16T00:30:00Z", "BOS @ NYK"),
        ("2026-01-16T00:30:00Z", "MIA @ ORL"),
    ]


def test_a_market_quoted_only_for_players_the_catalog_cannot_name_is_still_indexed(board, client):
    with board.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE sportsbook_prop_latest SET market_category = 'REB' "
                "WHERE canonical_player_id IN (:uncatalogued, :teamless)"
            ),
            {"uncatalogued": UNCATALOGUED[0], "teamless": TEAMLESS[0]},
        )

    status, body = _get(client, "date=2026-01-15")

    assert status == 200
    assert [entry for entry in body["markets"] if entry["market"] in {"PTS", "REB"}] == [
        {
            "market": "PTS",
            "players": 8,
            "book_only_unnamed": 0,
            "sources": ["dabble", "prizepicks", "draftkings", "fanduel"],
        },
        {"market": "REB", "players": 0, "book_only_unnamed": 2, "sources": ["draftkings"]},
    ]


def test_a_dfs_only_market_has_no_book_lines(board, client):
    assert _get(client, "date=2026-01-15&market=FG3A") == (
        200,
        {
            "date": "2026-01-15",
            "season": SEASON,
            "games": _games(
                [
                    {
                        "player_id": 201939,
                        "name": "Stephen Curry",
                        "team": "GSW",
                        "injury_status": None,
                        "lines": {"dabble": 11.5},
                        "line_prices": {"dabble": {"over": -118, "under": -108}},
                        "line_labels": {},
                        "book_lines": None,
                    }
                ],
                [
                    {
                        "player_id": 1628369,
                        "name": "Jayson Tatum",
                        "team": "BOS",
                        "injury_status": "Questionable",
                        "lines": {"dabble": 8.5},
                        "line_prices": {"dabble": {"over": -125, "under": None}},
                        "line_labels": {},
                        "book_lines": None,
                    }
                ],
            ),
            "sources": SOURCES,
            "players_total": 2,
            "omitted": {"book_only_unnamed": 0},
        },
    )


def test_a_started_game_serves_its_closing_set_not_the_line_posted_after_tip(board, client):
    status, body = _get(client, f"date=2026-01-15&market=PTS&game={STARTED}")

    assert status == 200
    assert body["games"] == [{**GAMES[0], "players": [CURRY_PTS, LEBRON_PTS]}]
    assert body["players_total"] == 2


def test_the_team_filter_keeps_one_teams_rows_and_an_out_player_stays_in(board, client):
    status, body = _get(client, "date=2026-01-15&market=PTS&team=nyk")

    assert status == 200
    assert body["games"] == [{**GAMES[1], "players": [BRUNSON_PTS]}]
    assert body["players_total"] == 1


def test_the_sources_filter_narrows_rows_lines_books_and_the_source_list(board, client):
    status, body = _get(client, "date=2026-01-15&market=PTS&sources=prizepicks,fanduel")

    assert status == 200
    assert body["sources"] == [SOURCES[1], SOURCES[3]]
    assert body["games"] == _games(
        [],
        [
            NAMESAKE_PTS,
            {
                **TATUM_PTS,
                "lines": {"prizepicks": 28.5},
                "line_prices": {},
                "book_lines": {
                    "as_of": "2026-01-15T23:54:00Z",
                    "closing": False,
                    "books": [TATUM_PTS["book_lines"]["books"][1]],
                },
            },
            {**BRUNSON_PTS, "lines": {"prizepicks": 26.5}, "line_prices": {}},
        ],
    )
    # Hauser is quoted only by DraftKings, which the filter drops.
    assert body["players_total"] == 3


def test_the_index_counts_only_the_filtered_game_and_sources(board, client):
    status, body = _get(client, f"date=2026-01-15&game={LATER}&sources=draftkings")

    assert status == 200
    assert body["games"] == [GAMES[1]]
    assert body["markets"] == [
        {"market": "PTS", "players": 2, "book_only_unnamed": 2, "sources": ["draftkings"]},
        {"market": "3PM", "players": 1, "book_only_unnamed": 0, "sources": ["draftkings"]},
    ]


def test_a_date_with_no_games_is_an_empty_board(board, client):
    empty = {"date": "2026-01-14", "season": SEASON, "games": [], "sources": []}

    assert _get(client, "date=2026-01-14") == (200, {**empty, "markets": []})
    assert _get(client, "date=2026-01-14&market=PTS") == (
        200,
        {**empty, "players_total": 0, "omitted": {"book_only_unnamed": 0}},
    )


@pytest.mark.parametrize(
    ("query", "parameters"),
    [
        ("date=2026-01-15&market=XYZ", ["market"]),
        ("date=2026-01-15&market=pts", ["market"]),
        ("market=PTS", ["date"]),
        ("date=2026-1-15", ["date"]),
        ("date=2026-01-15&team=XXX", ["team"]),
        ("date=2026-01-15&game=601", ["game"]),
        ("date=2026-01-15&sources=dabble,offshore", ["sources"]),
        ("date=2026-01-15&market=PTS&market=REB", ["market"]),
        ("date=2026-01-15&player=2544", ["player"]),
    ],
)
def test_invalid_parameters_are_400_invalid_input(board, client, query, parameters):
    status, body = _get(client, query)

    assert status == 400
    assert body["error"]["code"] == "invalid_input"
    assert body["error"]["details"] == {"parameters": parameters}


def test_the_board_requires_authentication_before_reading(client, dependencies, monkeypatch):
    dependencies.slate_board_service = Mock()
    monkeypatch.setattr("app.utils.auth.get_firebase_app", lambda: object())

    status, body = _get(client, "date=2026-01-15&market=PTS")

    assert (status, body["error"]["code"]) == (401, "authentication_required")
    dependencies.slate_board_service.get_board.assert_not_called()


#: Four more 2026-01-15 games, none of them posted.
EXTRA_GAMES = [
    _event(f"00225006{index:02d}", away, home, LATER_TIP + timedelta(minutes=30 * index))
    for index, (away, home) in enumerate(
        (
            (
                TeamEvidence(canonical_id=1610612748, abbreviation="MIA"),
                TeamEvidence(canonical_id=1610612753, abbreviation="ORL"),
            ),
            (
                TeamEvidence(canonical_id=1610612743, abbreviation="DEN"),
                TeamEvidence(canonical_id=1610612762, abbreviation="UTA"),
            ),
            (
                TeamEvidence(canonical_id=1610612742, abbreviation="DAL"),
                TeamEvidence(canonical_id=1610612745, abbreviation="HOU"),
            ),
            (
                TeamEvidence(canonical_id=1610612749, abbreviation="MIL"),
                TeamEvidence(canonical_id=1610612741, abbreviation="CHI"),
            ),
        ),
        start=4,
    )
]


def test_the_slate_is_read_in_the_same_statements_whatever_its_game_count(board, client):
    statements = []
    sqlalchemy_event.listen(
        board.engine, "before_cursor_execute", lambda *arguments: statements.append(arguments[2])
    )

    def reads():
        statements.clear()
        status, body = _get(client, "date=2026-01-15&market=PTS")
        assert status == 200
        return len(body["games"]), Counter(
            table for statement in statements for table in re.findall(r"FROM (\w+)", statement)
        )

    two_games, two_reads = reads()
    board.service.event_catalog.repository.publish(
        SEASON, pd.DataFrame(EXTRA_GAMES), NOW - timedelta(hours=1)
    )
    six_games, six_reads = reads()

    assert (two_games, six_games) == (2, 6)
    assert two_reads == six_reads
    assert two_reads == {
        "event_catalog": 2,
        "latest_player_projections": 1,
        "projection_provider_polls": 1,
        # One closing-set lookup for every DFS provider, never per game.
        "projection_closing_sets": 1,
        "projection_closing_memberships": 1,
        # The polls behind PrizePicks' unpriced lines, then every observation in them, each read
        # once: two statements, no self-join.
        "projection_observations": 2,
        "injury_snapshots": 1,
        "sportsbook_prop_latest": 1,
        # Every player only a book quotes is named in one statement.
        "athlete_catalog": 1,
    }
