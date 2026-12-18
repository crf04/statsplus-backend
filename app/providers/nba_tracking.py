"""NBA.com per-game feeds: player tracking and the official box score.

Three ``stats.nba.com`` endpoints, all sent with ``nba_api``'s standard
``STATS_HEADERS`` (hand-written headers time out from Railway):

* ``boxscoreplayertrackv3``, one call per game: ``reboundChances*``, touches,
  secondary and free-throw assists, contested, uncontested and rim-defended
  shots, distance and speed (``BOX_TRACK_COUNTS``, ``BOX_TRACK_MEASURES``) for
  every player the box score lists, 0-rebound players included;
* ``leaguedashptstats`` (Passing, Totals), one call per game day: one GP=1 row
  per player who played that day, with ``POTENTIAL_AST``, passes made and
  received and assist points created (``DAY_PASSING_COUNTS``);
* ``boxscoretraditionalv3``, one call per game: NBA's official box score, the
  counts sportsbooks settle on, with next-day stat corrections that PBP Stats,
  NBA LiveData and even ``playergamelogs`` can miss (crf04/statsplus-backend#763).

The day feed's ``Rebounding`` sibling is deliberately not used: it leaves out
every player with 0 rebounds.  Empty bodies and timeouts of the tracking feeds
are retried; the box score is fetched once.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import date
from typing import Any

import requests

from app.utils.telemetry import ProviderResponseError

ATTEMPTS = 4
BACKOFF_SECONDS = 2.0
TIMEOUT_SECONDS = 30

#: Stored tracking column -> ``boxscoreplayertrackv3`` whole-count statistic.
BOX_TRACK_COUNTS = {
    "reb_chances": "reboundChancesTotal",
    "oreb_chances": "reboundChancesOffensive",
    "dreb_chances": "reboundChancesDefensive",
    "touches": "touches",
    "secondary_ast": "secondaryAssists",
    "ft_ast": "freeThrowAssists",
    "contested_fgm": "contestedFieldGoalsMade",
    "contested_fga": "contestedFieldGoalsAttempted",
    "uncontested_fgm": "uncontestedFieldGoalsMade",
    "uncontested_fga": "uncontestedFieldGoalsAttempted",
    "rim_dfgm": "defendedAtRimFieldGoalsMade",
    "rim_dfga": "defendedAtRimFieldGoalsAttempted",
}
#: Stored tracking column -> ``boxscoreplayertrackv3`` decimal statistic.
BOX_TRACK_MEASURES = {"dist_miles": "distance", "avg_speed": "speed"}
#: Stored tracking column -> ``leaguedashptstats`` Passing header.
DAY_PASSING_COUNTS = {
    "potential_ast": "POTENTIAL_AST",
    "passes_made": "PASSES_MADE",
    "passes_received": "PASSES_RECEIVED",
    "ast_pts_created": "AST_PTS_CREATED",
}

#: Ledger stat name -> ``boxscoretraditionalv3`` player statistic.
BOX_SCORE_STATS = {
    "PTS": "points",
    "REB": "reboundsTotal",
    "OREB": "reboundsOffensive",
    "DREB": "reboundsDefensive",
    "AST": "assists",
    "STL": "steals",
    "BLK": "blocks",
    "TOV": "turnovers",
    "FGM": "fieldGoalsMade",
    "FGA": "fieldGoalsAttempted",
    "FG3M": "threePointersMade",
    "FG3A": "threePointersAttempted",
    "FTM": "freeThrowsMade",
    "FTA": "freeThrowsAttempted",
    "PF": "foulsPersonal",
}


def _standard_headers() -> dict[str, str]:
    from nba_api.stats.library.http import STATS_HEADERS

    return dict(STATS_HEADERS)


class NBATrackingProvider:
    """Fetch the two tracking feeds, retrying empty bodies and timeouts."""

    def __init__(
        self,
        *,
        attempts: int = ATTEMPTS,
        backoff_seconds: float = BACKOFF_SECONDS,
        timeout: float = TIMEOUT_SECONDS,
        pace_seconds: float = 0.0,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.attempts = attempts
        self.backoff_seconds = backoff_seconds
        self.timeout = timeout
        self.pace_seconds = pace_seconds
        self._sleep = sleep
        self._monotonic = monotonic
        self._pace_lock = threading.Lock()
        self._next_box_score: float | None = None

    def fetch_game_player_track(self, game_id: str) -> dict[int, dict[str, int | float | None]]:
        """``{player_id: {"minutes", *BOX_TRACK_COUNTS, *BOX_TRACK_MEASURES}}`` for one game.

        An empty mapping means the game's tracking is not published yet.
        """

        from nba_api.stats.library.http import NBAStatsHTTP

        # The raw response, not the BoxScorePlayerTrackV3 endpoint class: that
        # class parses on construction and raises AttributeError on an
        # unpublished game (no players, null team statistics), which this
        # parser reads as "not published yet".
        payload = self._call(
            lambda: NBAStatsHTTP()
            .send_api_request(
                endpoint="boxscoreplayertrackv3",
                parameters={"GameID": game_id},
                headers=_standard_headers(),
                timeout=self.timeout,
            )
            .get_dict()
        )
        return parse_box_score_player_track(payload)

    def fetch_day_passing(self, season: str, day: date) -> dict[int, dict[str, int | None]]:
        """``{player_id: {*DAY_PASSING_COUNTS}}`` for every player who played on ``day``."""

        from nba_api.stats.endpoints import LeagueDashPtStats

        stamp = day.strftime("%m/%d/%Y")
        payload = self._call(
            lambda: LeagueDashPtStats(
                pt_measure_type="Passing",
                per_mode_simple="Totals",
                player_or_team="Player",
                season=season,
                season_type_all_star="Regular Season",
                date_from_nullable=stamp,
                date_to_nullable=stamp,
                headers=_standard_headers(),
                timeout=self.timeout,
            ).get_dict()
        )
        return parse_day_passing(payload)

    def fetch_game_box_score(
        self, game_id: str, *, timeout: float, finish_within: float
    ) -> dict[int, dict[str, int]]:
        """``{player_id: {stat: count}}`` from NBA's official box score of one game.

        One request, never retried: the ledger's next run is the retry.  Requests
        start at least ``pace_seconds`` apart, like the tracking refresh's
        throttle between games, but a slow request never holds up the next.  A
        request whose pacing wait plus ``timeout`` could outlast
        ``finish_within`` seconds is not made.
        """

        from nba_api.stats.library.http import NBAStatsHTTP

        with self._pace_lock:
            now = self._monotonic()
            start = now if self._next_box_score is None else max(now, self._next_box_score)
            if start - now + timeout > finish_within:
                raise ProviderResponseError("boxscoretraditionalv3 could not answer in the time left")
            self._next_box_score = start + self.pace_seconds
        if start > now:
            self._sleep(start - now)
        payload = (
            NBAStatsHTTP()
            .send_api_request(
                endpoint="boxscoretraditionalv3",
                parameters={
                    "GameID": game_id,
                    "StartPeriod": 0,
                    "EndPeriod": 0,
                    "StartRange": 0,
                    "EndRange": 0,
                    "RangeType": 0,
                },
                headers=_standard_headers(),
                timeout=timeout,
            )
            .get_dict()
        )
        return parse_box_score_traditional(payload)

    def _call(self, request: Callable[[], Any]) -> Any:
        last: Exception | None = None
        for attempt in range(self.attempts):
            if attempt:
                self._sleep(self.backoff_seconds * attempt)
            try:
                return request()
            except (requests.RequestException, ValueError, KeyError) as error:
                # An empty or truncated body surfaces as a JSON decode error.
                last = error
        raise ProviderResponseError(f"NBA tracking feed failed after {self.attempts} attempts: {last}")


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0 or value != int(value):
        return None
    return int(value)


def _measure(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value < float("inf"):
        return None
    return float(value)


def parse_box_score_player_track(payload: Any) -> dict[int, dict[str, int | float | None]]:
    """Per-player tracking values from a ``boxscoreplayertrackv3`` document.

    A statistic the document leaves out, or one that is not a non-negative
    number, is ``None`` (not collected), never 0.
    """

    box = payload.get("boxScorePlayerTrack") if isinstance(payload, dict) else None
    if not isinstance(box, dict):
        raise ProviderResponseError("boxscoreplayertrackv3 has no boxScorePlayerTrack document")
    players: dict[int, dict[str, int | float | None]] = {}
    for side in ("homeTeam", "awayTeam"):
        for player in (box.get(side) or {}).get("players") or []:
            stats = player.get("statistics") or {}
            players[int(player["personId"])] = {
                "minutes": _minutes_played(stats.get("minutes")),
                **{column: _count(stats.get(field)) for column, field in BOX_TRACK_COUNTS.items()},
                **{column: _measure(stats.get(field)) for column, field in BOX_TRACK_MEASURES.items()},
            }
    return players


def parse_box_score_traditional(payload: Any) -> dict[int, dict[str, int]]:
    """Per-player counting stats from a ``boxscoretraditionalv3`` document.

    The document is checked whole, every count of both teams' players whether
    or not the ledger publishes it: a row whose makes exceed its attempts,
    whose points disagree with its makes or whose rebounds disagree with their
    offensive and defensive split makes the document no reference.
    """

    box = payload.get("boxScoreTraditional") if isinstance(payload, dict) else None
    if not isinstance(box, dict):
        raise ProviderResponseError("boxscoretraditionalv3 has no boxScoreTraditional document")
    players: dict[int, dict[str, int]] = {}
    for side in ("homeTeam", "awayTeam"):
        team = box.get(side)
        rows = team.get("players") if isinstance(team, dict) else None
        if not isinstance(rows, list) or not rows:
            raise ProviderResponseError("boxscoretraditionalv3 lists no players for a team yet")
        for player in rows:
            stats = player.get("statistics") if isinstance(player, dict) else None
            if not isinstance(stats, dict) or not isinstance(player.get("personId"), int):
                raise ProviderResponseError("boxscoretraditionalv3 has a malformed player row")
            counts = {stat: _count(stats.get(field)) for stat, field in BOX_SCORE_STATS.items()}
            if None in counts.values() or not _consistent_box_score_counts(counts):
                raise ProviderResponseError("boxscoretraditionalv3 has an inconsistent player row")
            players[player["personId"]] = counts
    return players


def _consistent_box_score_counts(counts: dict[str, int]) -> bool:
    return (
        0 <= counts["FGM"] - counts["FG3M"] <= counts["FGA"] - counts["FG3A"]
        and counts["FG3M"] <= counts["FG3A"]
        and counts["FTM"] <= counts["FTA"]
        and counts["PTS"] == 2 * counts["FGM"] + counts["FG3M"] + counts["FTM"]
        and counts["REB"] == counts["OREB"] + counts["DREB"]
    )


def _minutes_played(value: Any) -> int:
    """Whole seconds played from ``"38:48"``; 0 for a DNP or a blank clock."""

    try:
        minutes, seconds = str(value).split(":")
        return int(minutes) * 60 + int(seconds)
    except ValueError:
        return 0


def parse_day_passing(payload: Any) -> dict[int, dict[str, int | None]]:
    """``{player_id: {*DAY_PASSING_COUNTS}}`` from a ``leaguedashptstats`` Passing document.

    ``PLAYER_ID`` and ``POTENTIAL_AST`` are required; a missing optional
    header leaves its column ``None`` for every player.
    """

    sets = payload.get("resultSets") if isinstance(payload, dict) else None
    if not sets:
        raise ProviderResponseError("leaguedashptstats has no result set")
    headers = sets[0]["headers"]
    if "PLAYER_ID" not in headers or "POTENTIAL_AST" not in headers:
        raise ProviderResponseError("leaguedashptstats Passing lacks PLAYER_ID or POTENTIAL_AST")
    id_index = headers.index("PLAYER_ID")
    indexes = {
        column: headers.index(field) for column, field in DAY_PASSING_COUNTS.items() if field in headers
    }
    return {
        int(row[id_index]): {
            column: _count(row[indexes[column]]) if column in indexes else None
            for column in DAY_PASSING_COUNTS
        }
        for row in sets[0]["rowSet"]
    }


__all__ = [
    "BOX_SCORE_STATS",
    "BOX_TRACK_COUNTS",
    "BOX_TRACK_MEASURES",
    "DAY_PASSING_COUNTS",
    "NBATrackingProvider",
    "parse_box_score_player_track",
    "parse_box_score_traditional",
    "parse_day_passing",
]
