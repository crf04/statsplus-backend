"""Resolve every Target for one account against one Slate Date.

A Target is an opponent plus the Qualifiers a player has to meet (#244).  This
service answers the day-scoped question the Slate and Targets pages ask: for
the viewed date, which Targets have a game, who on the opposing side meets
every Qualifier, and what does the opponent's defense look like on those
slices right now.

Resolution reads no NBA or DFS provider.  It composes two governed reads that
already exist: the Slate for the date, and -- for each game a Target's
opponent plays -- the Matchup document for that game.  Both are database-only
compositions over the durable seams (slate events, Player Pool, Player Diet
facts, team windows, injuries).  Composing from the Matchup rather than
re-deriving from those seams is deliberate: a Target's per-slice shares, thin
evidence, posted markets, injury badges, participant status, defense-sheet
values and player ordering are then the Matchup's own values, so the two
surfaces cannot disagree about the same game -- including which evidence named
that game's players, since a completed game resolves against the same
canonical game-log participants the Matchup page lists.  One Matchup is read
at most once per request however many Targets name the teams in it, and a game
no Target names is never read at all.

What resolution adds of its own is the Qualifier conjunction, and nothing
else: no threshold, floor, or verdict is recomputed here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from app.config.settings import RuntimeSettings
from app.domain.nba_events import season_for_game_id
from app.domain.player_diet_taxonomy import PLAYER_DIET_SLICE_LABELS
from app.domain.target_statistics import (
    TARGET_STAT_KEYS,
    season_average_value,
    target_stat_columns,
    target_stat_market,
)
from app.models.target import (
    POSITION_QUALIFIER_BASE,
    SEASON_AVERAGE_QUALIFIER_BASE,
    TARGET_COMPARATOR_TESTS,
)
from app.services.matchup import season_sample_thin
from app.services.matchup_reuse import ComposedMatchupCache, PublicationSnapshotReuse
from app.services.matchup_snapshot import (
    SnapshotMatchups,
    read_game_matchup,
    request_matchups,
)
from app.services.player_pool import PoolRead, PoolReadReader
from app.services.publication_snapshot_calls import accepts_keyword
from app.services.request_reads import request_read_scope
from app.services.research_season import (
    event_season,
    refuse_evidence_after_game,
    season_context,
    selected_season,
)
from app.services.response_provenance import (
    matchup_generation,
    provenance_block,
    target_sources,
)
from app.services.slate_fallback import read_slate
from app.services.target_backtest import rule_share
from app.services.target_conditions import date_is_kept, minutes_are_kept

_WINDOW_NAMES = ("season", "last_15")

#: The Qualifier kinds that read the player, not a Diet slice.
_PLAYER_RULE_BASES = (POSITION_QUALIFIER_BASE, SEASON_AVERAGE_QUALIFIER_BASE)

#: An idle opponent has no game, so no evidence named participants for it and
#: there is no source to report.
_IDLE = {
    "status": "unavailable",
    "source": None,
    "context": None,
    "unavailable_reason": "opponent_idle",
}


class TargetReader(Protocol):
    def list_targets(self, firebase_uid: str) -> Sequence[Mapping[str, Any]]: ...


class SlateReader(Protocol):
    def get_slate(self, requested_date: str | None = None) -> Mapping[str, Any]: ...


class MatchupReader(Protocol):
    def get_matchup(self, *, game_id: str) -> Mapping[str, Any]: ...


class SeasonSummaryReader(Protocol):
    def get_player_summaries(
        self, season: str, player_ids: Sequence[int], *, publication_snapshot: Any | None = None
    ) -> Mapping[int, Any]: ...


class CatalogReader(Protocol):
    def get_positions(self, season: str) -> Mapping[int, str]: ...


class TargetResolutionService:
    """Evaluate one account's Targets against one ET Slate Date."""

    def __init__(
        self,
        *,
        targets: TargetReader,
        slates: SlateReader,
        matchups: MatchupReader,
        publication_reader: Any | None = None,
        injuries: Any | None = None,
        settings: RuntimeSettings | None = None,
        snapshot_reuse: PublicationSnapshotReuse | None = None,
        matchup_cache: ComposedMatchupCache | None = None,
        player_logs: SeasonSummaryReader | None = None,
        athlete_catalog: CatalogReader | None = None,
        engine: Any | None = None,
        player_pool: PoolReadReader | None = None,
    ) -> None:
        # Both optional readers serve the player rules Diet shares do not:
        # a Position comes from the athlete catalog and a season average from
        # the player's Regular Season log.  Without them no player has a
        # Position and no season average can be judged.
        self.player_logs = player_logs
        self.athlete_catalog = athlete_catalog
        self.targets = targets
        self.slates = slates
        self.matchups = matchups
        # Every collaborator below is optional and every one is required
        # together: they let ``resolve`` compose every game from one
        # Publication snapshot with a stored-only injury reader, the same two
        # promises the preview (#253) already makes for its own read. Missing
        # any of them keeps today's per-game ``matchups.get_matchup``
        # behavior, live injuries included, unchanged.
        self.publication_reader = publication_reader
        self.injuries = injuries
        self.settings = settings
        # Optional reuse (#422): one captured snapshot per process while the
        # live generation holds, and composed Matchups shared through Redis.
        self.snapshot_reuse = snapshot_reuse
        self.matchup_cache = matchup_cache
        # A selected season's capture and every game's reads share one
        # repeatable-read scope, as the slate edges' do (crf04/statsplus#423).
        self._engine = engine
        # The pool reader every Matchup reads: one read of it serves every
        # game a Target names.
        self.player_pool = player_pool

    def resolve(
        self,
        firebase_uid: str,
        *,
        requested_date: str | None = None,
        fallback: str | None = None,
    ) -> dict[str, Any]:
        """Return every Target for the caller, live ones first.

        The date is the Slate's own: an absent date is that service's current
        ET Slate Date and a malformed one is its ``invalid_input`` refusal,
        so a Targets page and a Slate page always agree about which day they
        are showing.  ``fallback`` is ``previous_game_day``, ``next_game_day`` or absent, as the
        Slate reads it (``slate_fallback.read_slate``).
        """

        slate = read_slate(self._slate, requested_date, fallback)
        # A selected Evidence season (``season_scoped``) after the Slate
        # games' own season is refused: a game's schedule facts are its own
        # season's (crf04/statsplus#330 AC9).
        for game in slate["games"]:
            refuse_evidence_after_game(self.publication_reader, season_for_game_id(game["game_id"]))
        games = self._games_by_tricode(slate["games"])
        read_matchups: dict[str, Mapping[str, Any]] = {}
        positions: dict[str, Mapping[int, str]] = {}
        engine = None if selected_season(self.publication_reader) is None else self._engine

        live: list[dict[str, Any]] = []
        idle: list[dict[str, Any]] = []
        targets = self.targets.list_targets(firebase_uid)
        with request_read_scope(engine, repeatable_read=True) as read_scope:
            matchups = self._request_matchups(
                read_scope=None if engine is None else read_scope,
                pool_read=self._pool_read(games, targets, connection=read_scope[0]),
            )
            for target in targets:
                resolved = self._resolve_target(
                    target,
                    games,
                    read_matchups,
                    matchups=matchups,
                    positions=positions,
                    slate_date=slate["slate_date"],
                    pool=(slate.get("freshness") or {}).get("pool"),
                    schedule=(slate.get("freshness") or {}).get("schedule"),
                )
                (idle if resolved["game"] is None else live).append(resolved)
        shared = bool(read_matchups) and isinstance(matchups, SnapshotMatchups)
        context = season_context(self.publication_reader, getattr(matchups, "snapshot", None), lambda: None)
        return {
            **({} if context is None else {"season_context": context}),
            "slate_date": slate["slate_date"],
            "targets": live + idle,
            # The one generation every composed Matchup read, with any
            # retained Publication a past game's participants came from; none
            # when no Target composed one, or when each captured its own.
            "provenance": provenance_block(
                matchups.snapshot if shared else None,
                target_sources(slate, read_matchups.values()),
                also=matchup_generation(read_matchups.values()) if shared else (),
            ),
        }

    def _slate(self, requested_date: str | None) -> Mapping[str, Any]:
        """The Slate of ``requested_date``, its neighbouring dates read only for a day without games.

        A Targets answer never shows them, and ``read_slate`` falls back on
        them only when the day lists no game.
        """

        if not accepts_keyword(self.slates.get_slate, "neighbours"):
            return self.slates.get_slate(requested_date)
        slate = self.slates.get_slate(requested_date, neighbours=False)
        # The reread names the day the first read resolved, so a request
        # spanning ET midnight cannot answer for the next day.
        return slate if slate["games"] else self.slates.get_slate(slate["slate_date"])

    def _pool_read(
        self,
        games: Mapping[str, tuple[Mapping[str, Any], str, str]],
        targets: Sequence[Mapping[str, Any]],
        *,
        connection: Any | None = None,
    ) -> PoolRead | None:
        """One read of the pool of every game a Target names, which each composes from.

        The Slate counted from a roster read of every game; a Target composes
        only the games it names, so only theirs are read in full.  On the
        request's ``connection`` it reads in the snapshot the games compose in.
        """

        if self.player_pool is None or self.settings is None:
            return None
        named = {games[target["opponent"]][0]["game_id"] for target in targets if target["opponent"] in games}
        seasons = {event_season(self.settings, game_id, None) for game_id in named}
        if len(seasons) != 1:
            return None
        return self.player_pool.read_games(season=seasons.pop(), game_ids=named, connection=connection)

    def _request_matchups(
        self, *, read_scope: tuple[Any, Any] | None = None, pool_read: PoolRead | None = None
    ) -> MatchupReader:
        """One reader for this whole resolve, reading no provider.

        A distinct game a Target names is already composed at most once
        (``_resolve_target``'s own ``read_matchups`` cache); this additionally
        makes every one of those composes share one Publication snapshot
        instead of ``self.matchups.get_matchup`` capturing its own per call,
        and reads injuries from the caller's stored-only reader instead of
        the live one ``get_matchup`` would use -- the same two promises the
        preview (#253) already makes for its own ``today`` call, so a
        pre-tip game with a stale stored override cannot start a synchronous
        provider refresh, let alone a write, inside this GET.
        """

        return request_matchups(
            composer=self.matchups,
            publication_reader=self.publication_reader,
            injuries=self.injuries,
            settings=self.settings,
            snapshot_reuse=self.snapshot_reuse,
            cache=self.matchup_cache,
            read_scope=read_scope,
            pool_read=pool_read,
        )

    def today(
        self,
        target: Mapping[str, Any],
        *,
        matchups: MatchupReader | None = None,
    ) -> dict[str, Any] | None:
        """Whether one Target mapping fires on the current Slate Date.

        The Lab's one line for a Draft Target: ``None`` when the opponent is
        idle today, else the game as ``resolve`` reports it and ``fit_count``,
        the number of opposing participants meeting every Qualifier by the
        same rule -- thin players included, as ``resolve`` includes them.
        Nothing here reads the caller's stored Targets, so the mapping need
        not be one.

        A caller holding one Publication generation for a whole response
        passes ``matchups`` that composes the game's Matchup from it; the
        service's own reader is not consulted then.
        """

        return self.today_with_sources(target, matchups=matchups)[0]

    def today_with_sources(
        self,
        target: Mapping[str, Any],
        *,
        matchups: MatchupReader | None = None,
    ) -> tuple[
        dict[str, Any] | None,
        dict[str, Mapping[str, Any]],
        list[Mapping[str, Any]],
    ]:
        """``today``, paired with the sources and generation it was read from.

        The sources are the Slate's schedule and, when the opponent plays, the
        composed Matchup's own pool and injury reads; an idle answer read the
        Slate's. The generation is the composed Matchup's own entries, empty
        when none was composed. ``today`` is ``None`` exactly when no Matchup
        was composed.
        """

        slate = self.slates.get_slate(None)
        read_matchups: dict[str, Mapping[str, Any]] = {}
        resolved = self._resolve_target(
            target,
            self._games_by_tricode(slate["games"]),
            read_matchups,
            matchups=self.matchups if matchups is None else matchups,
            positions={},
            slate_date=slate["slate_date"],
        )
        sources = target_sources(slate, read_matchups.values())
        generation = matchup_generation(read_matchups.values())
        if resolved["game"] is None:
            return None, sources, generation
        return (
            {"game": resolved["game"], "fit_count": len(resolved["players"])},
            sources,
            generation,
        )

    def _resolve_target(
        self,
        target: Mapping[str, Any],
        games: Mapping[str, tuple[Mapping[str, Any], str, str]],
        read_matchups: dict[str, Mapping[str, Any]],
        *,
        matchups: MatchupReader,
        positions: dict[str, Mapping[int, str]],
        slate_date: str,
        pool: Mapping[str, Any] | None = None,
        schedule: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve one Target against an indexed Slate, reading each game once.

        ``read_matchups`` is the request's cache: a game already read for an
        earlier Target is not read again for this one.
        """

        scheduled = games.get(target["opponent"])
        if scheduled is None:
            return self._idle(target)
        game, opponent_side, filtered_side = scheduled
        game_id = game["game_id"]
        if game_id not in read_matchups:
            read_matchups[game_id] = read_game_matchup(matchups, game, pool, schedule)
        return self._live(
            target,
            game,
            opponent_side,
            filtered_side,
            read_matchups[game_id],
            slate_date,
            # The game's own capture: a past game of an Unpublished Season
            # composed as of its tip, so its fits' logs read as of it too.
            snapshot=(
                matchups.game_snapshot(game)
                if isinstance(matchups, SnapshotMatchups)
                else getattr(matchups, "snapshot", None)
            ),
            evidence_season=getattr(matchups, "season", None),
            positions=positions,
        )

    @staticmethod
    def _games_by_tricode(
        games: Sequence[Mapping[str, Any]],
    ) -> dict[str, tuple[Mapping[str, Any], str, str]]:
        """Index the date's games by each side's tricode.

        The value names the game and which side of it a Target aimed at that
        tricode is the opponent of, so the side being filtered is always the
        other one.
        """

        indexed: dict[str, tuple[Mapping[str, Any], str, str]] = {}
        for game in games:
            for opponent_side, filtered_side in (
                ("away_team", "home_team"),
                ("home_team", "away_team"),
            ):
                tricode = game[opponent_side]["tricode"]
                indexed.setdefault(tricode, (game, opponent_side, filtered_side))
        return indexed

    @staticmethod
    def _idle(target: Mapping[str, Any]) -> dict[str, Any]:
        """Shape a Target whose opponent does not play on the viewed date.

        Its Qualifiers and note still come back so the Targets page can manage
        it, but there is no game, nobody to filter, and no game-scoped window
        to read a defense sheet from.
        """

        return {
            "target": dict(target),
            "game": None,
            "stat_columns": _stat_columns(target),
            "context": [],
            "availability": dict(_IDLE),
            "players": [],
        }

    def _live(
        self,
        target: Mapping[str, Any],
        game: Mapping[str, Any],
        opponent_side: str,
        filtered_side: str,
        matchup: Mapping[str, Any],
        slate_date: str,
        *,
        snapshot: Any | None,
        evidence_season: str | None,
        positions: dict[str, Mapping[int, str]],
    ) -> dict[str, Any]:
        opponent_team_id = int(game[opponent_side]["team_id"])
        opponent_sheet = next(
            team["defense_sheet"] for team in matchup["teams"] if int(team["team_id"]) == opponent_team_id
        )
        league = matchup["league"]
        availability = self._participant_availability(matchup)
        qualifiers = list(target["qualifiers"])
        stat_columns = _stat_columns(target)
        published_season = (matchup.get("as_of") or {}).get("season")
        conditions = target.get("conditions")
        condition_kept = date_is_kept(conditions, slate_date)
        defender = conditions.get("defender") if conditions else None
        if defender:
            out = any(
                entry.get("canonical_player_id") == defender["player_id"]
                and entry.get("canonical_status") == "Out"
                for team in matchup.get("injuries", {}).get("teams", [])
                if team.get("team_id") == opponent_team_id
                for entry in team.get("entries", [])
            )
            if out:
                condition_kept = condition_kept and minutes_are_kept(defender, 0)
        return {
            "target": dict(target),
            "game": {
                "game_id": game["game_id"],
                "scheduled_at": game["scheduled_at"],
                "status": dict(game["status"]),
                # The same two teams twice, under both namings a reader needs:
                # by their role in the Target, and by the side of the Slate
                # card they sit on, which is the only way to print "AWAY @
                # HOME" without knowing which one the Target aims at.
                "opponent": self._team(game[opponent_side]),
                "opposing_team": self._team(game[filtered_side]),
                "away": self._team(game["away_team"]),
                "home": self._team(game["home_team"]),
            },
            "stat_columns": stat_columns,
            # One entry per Qualifier; Position and Average name no slice, so
            # theirs carry nulls for the defense-sheet fields.
            "context": [
                self._rule_context(qualifier)
                if qualifier["base"] in _PLAYER_RULE_BASES
                else self._context(qualifier, opponent_sheet, league)
                for qualifier in qualifiers
            ],
            "availability": availability,
            "players": (
                []
                if availability["status"] != "available" or not condition_kept
                else self._players(
                    qualifiers,
                    matchup["players"],
                    opponent_team_id,
                    # ``as_of.season`` names the Published Season; the rows are
                    # the Evidence season the reader composed them in, 2026-27
                    # for a selection before its cutover (crf04/statsplus#423),
                    # so Positions and season logs are read in it too.
                    season=evidence_season or published_season,
                    snapshot=snapshot,
                    positions=positions,
                    graded_stat=_graded_stat(target),
                    historical=matchup["experience"]["mode"] == "historical",
                )
            ),
        }

    @staticmethod
    def _team(side: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "team_id": int(side["team_id"]),
            "tricode": side["tricode"],
            "name": side["name"],
        }

    @staticmethod
    def _participant_availability(matchup: Mapping[str, Any]) -> dict[str, Any]:
        """Report the status of whatever named the opposing side's players.

        This is the Matchup's own Participants section, so a Target and the
        Matchup detail page always agree about the same game: a scheduled game
        resolves against the stored Player Pool, and a completed one resolves
        against the canonical game-log participants the Matchup page lists.
        ``source`` is restated in the ``experience.player_source`` vocabulary
        (``player_pool`` or ``game_logs``) so one word describes the evidence
        both surfaces are showing.
        """

        experience = matchup["experience"]
        participants = experience["sections"]["participants"]
        return {**participants, "source": experience["player_source"]}

    @staticmethod
    def _rule_context(qualifier: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "base": qualifier["base"],
            "slice_key": None,
            "label": None,
            "availability": None,
            "metrics": [],
        }

    @classmethod
    def _context(
        cls,
        qualifier: Mapping[str, Any],
        opponent_sheet: Mapping[str, Any],
        league: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Carry every defense-sheet row for one Qualifier's slice.

        The rows, their window values, and the Base/window availability that
        governs whether a window has a value at all are the Matchup's, so the
        number a Target shows for a slice is the number the Matchup shows.
        """

        base = qualifier["base"]
        slice_key = qualifier["slice_key"]
        league_rows = {row["key"]: row for row in league["defense_sheet"].get(base, ())}
        return {
            "base": base,
            "slice_key": slice_key,
            "label": PLAYER_DIET_SLICE_LABELS[slice_key],
            "availability": {
                window: dict(league["surface_availability"][base][window]) for window in _WINDOW_NAMES
            },
            "metrics": [
                {
                    "key": row["key"],
                    "label": row["label"],
                    "markets": list(row["markets"]),
                    "opponent": {window: row[window] for window in _WINDOW_NAMES},
                    "league": {
                        window: league_rows.get(row["key"], {}).get(window) for window in _WINDOW_NAMES
                    },
                }
                for row in opponent_sheet.get(base, ())
                if cls._names_slice(row["key"], slice_key)
            ],
        }

    @staticmethod
    def _names_slice(row_key: str, slice_key: str) -> bool:
        """Whether a defense-sheet row belongs to one Diet slice.

        A row key is the slice on its own when the slice and the statistic are
        the same name, and ``slice:stat`` otherwise.
        """

        return row_key == slice_key or row_key.startswith(f"{slice_key}:")

    def _players(
        self,
        qualifiers: Sequence[Mapping[str, Any]],
        players: Sequence[Mapping[str, Any]],
        opponent_team_id: int,
        *,
        season: str | None,
        snapshot: Any | None,
        positions: dict[str, Mapping[int, str]],
        graded_stat: str,
        historical: bool,
    ) -> list[dict[str, Any]]:
        """Name the opposing participants meeting every Qualifier.

        The Matchup already orders its players by Season scoring descending,
        so preserving its order is that ordering.  A thin diet, or a season
        average over too few games, is flagged, not excluded: the Target list
        never disagrees with the Matchup about who is in the game.  A
        game-log participant carries no posted markets, as on the Matchup page.
        """

        opposing = [player for player in players if int(player["team_id"]) != opponent_team_id]
        listed = self._positions(season, positions)
        summaries = self._summaries(opposing, season, snapshot)
        fits = []
        for player in opposing:
            canonical_id = int(player["canonical_id"])
            fit = self._fit(
                qualifiers,
                player,
                listed.get(canonical_id),
                summaries.get(canonical_id),
                graded_stat=graded_stat,
                historical=historical,
            )
            if fit is not None:
                fits.append(fit)
        return fits

    def _positions(self, season: str | None, memo: dict[str, Mapping[int, str]]) -> Mapping[int, str]:
        """Each player's Position group for the season, read once per request."""

        if season is None or self.athlete_catalog is None:
            return {}
        if season not in memo:
            memo[season] = {
                player_id: position
                for player_id, position in self.athlete_catalog.get_positions(season).items()
                if position
            }
        return memo[season]

    def _summaries(
        self,
        players: Sequence[Mapping[str, Any]],
        season: str | None,
        snapshot: Any | None,
    ) -> Mapping[int, Any]:
        """The players' Regular Season logs, for Average Qualifiers and stat columns."""

        if season is None or self.player_logs is None or not players:
            return {}
        return self.player_logs.get_player_summaries(
            season,
            [int(player["canonical_id"]) for player in players],
            publication_snapshot=snapshot,
        )

    def _fit(
        self,
        qualifiers: Sequence[Mapping[str, Any]],
        player: Mapping[str, Any],
        position: str | None,
        summary: Any | None,
        *,
        graded_stat: str,
        historical: bool,
    ) -> dict[str, Any] | None:
        shares = []
        thin = False
        for qualifier in qualifiers:
            base = qualifier["base"]
            if base == POSITION_QUALIFIER_BASE:
                # A player with no listed Position never fits one.
                if position is None or position not in qualifier["groups"]:
                    return None
                shares.append(rule_share(base))
                continue
            if base == SEASON_AVERAGE_QUALIFIER_BASE:
                if summary is None or summary.season_rate is None:
                    return None
                value = season_average_value(qualifier["stat"], summary.rate_rows)
                if value is None or not TARGET_COMPARATOR_TESTS[qualifier["comparator"]](
                    value, qualifier["threshold"]
                ):
                    return None
                thin = thin or (
                    self.settings is not None
                    and season_sample_thin(summary, self.settings.matchup_scores, qualifier["stat"])
                )
                shares.append(rule_share(base))
                continue
            base_facts = player["diet_shares"].get(base) or ()
            fact = next(
                (item for item in base_facts if item["key"] == qualifier["slice_key"]),
                None,
            )
            if fact is None:
                # No stored share for the slice is not a share of zero, so the
                # player is unjudged rather than judged to fit.
                return None
            season = fact["season"]
            if not TARGET_COMPARATOR_TESTS[qualifier["comparator"]](season["share"], qualifier["threshold"]):
                return None
            shares.append(
                {
                    "base": base,
                    "slice_key": qualifier["slice_key"],
                    "share": season["share"],
                    "league_average_share": season["league_average_share"],
                }
            )
            thin = thin or player["diet_thin"][base]
        return {
            "canonical_id": int(player["canonical_id"]),
            "name": player["name"],
            "team_id": int(player["team_id"]),
            "tricode": player["tricode"],
            "position": position,
            "posted_markets": list(player["posted_markets"]),
            "injury_badge_ref": player["injury_badge_ref"],
            "season_scoring": player["season_scoring"],
            # Every catalogue stat, so a fit shows whichever one its Target is
            # graded by, including a column added after this read; null
            # without a Regular Season log.
            "season_averages": {
                column: (
                    None
                    if summary is None or summary.season_rate is None
                    else season_average_value(column, summary.rate_rows)
                )
                for column in sorted(TARGET_STAT_KEYS)
            },
            # The graded stat's posted lines and Over/Under prices, in the
            # Matchup row's own shape, every provider kept: the web app picks
            # the majority line and the best price as its posted-line picker
            # does.  Empty for a stat no line is posted in (a /36 or % column).
            **_graded_lines(player, target_stat_market(graded_stat)),
            # The graded stat in the same Regular Season games as the
            # averages, newest first.  A completed game's Matchup withholds
            # its rows' recent games, so a fit of one does too.
            "last_five_games": [] if historical else _last_five(graded_stat, summary),
            "thin": thin,
            "shares": shares,
        }


def _graded_stat(target: Mapping[str, Any]) -> str:
    """The stat a Target is graded by: the saved choice, else its first column."""

    preferences = target.get("stat_preferences")
    if preferences and preferences.get("graded_by"):
        return str(preferences["graded_by"])
    return _stat_columns(target)[0]


def _graded_lines(player: Mapping[str, Any], market: str) -> dict[str, Any]:
    """``lines`` and ``line_prices`` of one Matchup row, cut to one market."""

    return {
        key: {
            provider: {market: markets[market]}
            for provider, markets in player[key].items()
            if market in markets
        }
        for key in ("lines", "line_prices")
    }


def _last_five(stat: str, summary: Any | None) -> list[dict[str, Any]]:
    """The stat in a player's last five Regular Season games, newest first."""

    if summary is None or summary.season_rate is None:
        return []
    newest = sorted(summary.rate_rows, key=lambda record: (record.game_date, record.game_id), reverse=True)
    return [
        {
            "game_id": str(record.game_id),
            "game_date": record.game_date.isoformat(),
            "value": season_average_value(stat, (record,)),
        }
        for record in newest[:5]
    ]


def _stat_columns(target: Mapping[str, Any]) -> list[str]:
    """The Target's stat columns: the saved choice, else the Backtest's defaults."""

    preferences = target.get("stat_preferences")
    if preferences:
        return list(preferences["columns"])
    return list(target_stat_columns(target["qualifiers"]))


__all__ = ["TargetResolutionService"]
