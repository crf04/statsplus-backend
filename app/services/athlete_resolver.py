"""Conservative resolution of provider athlete evidence to the season catalog."""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from app.domain.nba_teams import (
    NBA_TEAM_FULL_NAME_TO_TRICODE,
    canonical_nba_team_abbreviation,
)
from app.providers.dfs import (
    AthleteEvidence,
    PlayerProjectionMarket,
    TeamEvidence,
    normalize_timestamp,
)
from app.providers.nba_stats import validate_canonical_season
from app.services.athlete_mapping_errors import (
    DEFAULT_MAPPING_FAILURE_SUMMARY,
    AthleteMappingPersistenceError,
)


class MappingResolutionState(str, Enum):
    """Closed outcomes of one provider-evidence resolution attempt."""

    AUTO = "auto"
    MANUAL_APPROVED = "manual_approved"
    MANUAL_OVERRIDE = "manual_override"
    REJECTED = "rejected"
    MAPPING_CONFLICT = "mapping_conflict"
    AMBIGUOUS = "ambiguous"
    INACTIVE_ONLY = "inactive_only"
    TEAM_CONFLICT = "team_conflict"
    UNMATCHED = "unmatched"
    MISSING_IDENTITY = "missing_identity"
    REJECTION_CLEARED = "rejection_cleared"


#: Mapping states that withdrew an automatic claim from board comparisons
#: without retracting it.  The identity still belongs to the canonical athlete
#: the row names.
WITHDRAWN_CLAIM_STATES = frozenset(
    {
        MappingResolutionState.INACTIVE_ONLY.value,
        MappingResolutionState.AMBIGUOUS.value,
        MappingResolutionState.UNMATCHED.value,
    }
)


#: Resolution states that still assert a canonical claim for the identity.
#: Only these may hand a stored mapping to a caller that compares athletes;
#: every other governed state means the identity is suppressed, disputed, or
#: withdrawn, and must fail closed with no canonical athlete at all.
CLAIMING_MAPPING_STATES = frozenset(
    {
        MappingResolutionState.AUTO,
        MappingResolutionState.MANUAL_APPROVED,
        MappingResolutionState.MANUAL_OVERRIDE,
    }
)


#: Latin letters that Unicode decomposition cannot reduce to ASCII because the
#: stroke, bar, or ligature is part of the letter rather than a combining mark.
#: Only these documented substitutions are applied; nothing here is an alias,
#: nickname, or fuzzy rule.
_NON_DECOMPOSING_LATIN_LETTERS = {
    "ø": "o",
    "œ": "oe",
    "æ": "ae",
    "ł": "l",
    "đ": "d",
    "ð": "d",
    "þ": "th",
    "ħ": "h",
    "ŧ": "t",
    "ı": "i",
}
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})


@dataclass(frozen=True, slots=True)
class CanonicalAthlete:
    """Typed view of one season-scoped canonical athlete row."""

    season: str
    player_id: int
    display_name: str
    roster_status: str
    is_active: bool
    is_active_for_season: bool
    team_id: int | None = None
    team_name: str | None = None
    team_abbreviation: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> CanonicalAthlete:
        return cls(
            season=str(row.get("season") or ""),
            player_id=int(row["player_id"]),
            display_name=str(row.get("display_name") or ""),
            roster_status=str(row.get("roster_status") or ""),
            is_active=bool(row.get("is_active")),
            is_active_for_season=bool(row.get("is_active_for_season", row.get("is_active"))),
            team_id=(None if row.get("team_id") is None else int(row["team_id"])),
            team_name=(None if row.get("team_name") is None else str(row["team_name"])),
            team_abbreviation=(
                None
                if row.get("team_abbreviation") is None
                else str(row["team_abbreviation"]).strip().upper()
            ),
        )


@dataclass(frozen=True, slots=True)
class AthleteResolution:
    """Typed result retained by the board and mapping repository seams."""

    provider: str
    provider_evidence: AthleteEvidence
    season: str
    state: MappingResolutionState
    canonical_athlete: CanonicalAthlete | None = None
    candidates: tuple[CanonicalAthlete, ...] = ()
    reason: str | None = None
    #: Every distinct provider evidence one observation of this identity
    #: carried, when the observation is a contradiction the identity cannot be
    #: resolved from.  A single board read can report the same provider athlete
    #: ID under two different athletes, and the contradiction is the whole set
    #: rather than any one of them: governance has to be rechecked against all
    #: of it, or which market happened to be listed first would decide.  Empty
    #: for every observation that asserts one athlete, whose evidence is
    #: ``provider_evidence`` alone.
    contradictory_evidence: tuple[AthleteEvidence, ...] = ()
    #: When the provider observation behind this result was retrieved, in UTC.
    #: It is the provider's own instant, never a persistence time, so a slow
    #: read that lands after a later decision can still be recognized as older
    #: than it.  ``None`` when the caller observed no provider read.
    observed_at: datetime | str | None = None
    #: The teams of the game the observed market was posted for.  A name the
    #: catalog does not spell exactly is read against these rosters when the
    #: provider named no team for the athlete, so they travel with the result
    #: for the board to resolve one identity's markets together.
    event_teams: tuple[TeamEvidence, ...] = ()

    def __post_init__(self) -> None:
        provider = self.provider.strip().casefold() if isinstance(self.provider, str) else ""
        if not provider:
            raise ValueError("mapping provider must be a non-empty string")
        if not isinstance(self.provider_evidence, AthleteEvidence):
            raise ValueError("provider_evidence must be AthleteEvidence")
        season = validate_canonical_season(self.season)
        state = (
            self.state
            if isinstance(self.state, MappingResolutionState)
            else MappingResolutionState(self.state)
        )
        candidates = tuple(self.candidates)
        if any(not isinstance(candidate, CanonicalAthlete) for candidate in candidates):
            raise ValueError("mapping candidates must be CanonicalAthlete values")
        contradictory = tuple(self.contradictory_evidence)
        if any(not isinstance(item, AthleteEvidence) for item in contradictory):
            raise ValueError("contradictory evidence must be AthleteEvidence values")
        if state is MappingResolutionState.AUTO and self.canonical_athlete is None:
            raise ValueError("auto resolution requires a canonical athlete")
        object.__setattr__(self, "provider", provider)
        object.__setattr__(self, "season", season)
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "candidates", candidates)
        object.__setattr__(self, "contradictory_evidence", contradictory)
        object.__setattr__(self, "observed_at", normalize_timestamp(self.observed_at))
        object.__setattr__(self, "event_teams", tuple(self.event_teams))

    @property
    def provider_athlete_id(self) -> str | None:
        return self.provider_evidence.provider_id

    @property
    def asserted_evidence(self) -> tuple[AthleteEvidence, ...]:
        """Every provider evidence this observation asserts about the identity.

        One evidence for an ordinary observation, and the whole contradictory
        set for a fail-closed one, so a governance check reads the same thing
        the board actually observed rather than the representative it recorded.
        """

        return self.contradictory_evidence or (self.provider_evidence,)

    @property
    def canonical_player_id(self) -> int | None:
        return self.canonical_athlete.player_id if self.canonical_athlete else None

    @property
    def is_auto_qualifying(self) -> bool:
        return self.state is MappingResolutionState.AUTO and self.canonical_athlete is not None


def normalize_athlete_name(value: str | None) -> str:
    """Normalize accents and presentation punctuation for exact comparisons.

    Unicode decomposition removes combining marks, and the documented
    ``_NON_DECOMPOSING_LATIN_LETTERS`` table folds the Latin letters whose
    stroke or ligature is not a combining mark (``ø``, ``ł``, ``œ``, and the
    rest of that table) to their ASCII equivalents.  This deliberately does
    not apply aliases, initials, nicknames, or fuzzy similarity.  A normalized
    comparison is still exact after the reviewed Unicode/case/spacing
    normalization.
    """

    if not isinstance(value, str):
        return ""
    decomposed = unicodedata.normalize("NFKD", value).casefold()
    without_marks = "".join(char for char in decomposed if not unicodedata.combining(char))
    folded = "".join(_NON_DECOMPOSING_LATIN_LETTERS.get(char, char) for char in without_marks)
    tokens = [
        "".join(char for char in token if char.isalnum())
        for token in folded.replace("_", " ").replace(",", " ").split()
    ]
    tokens = [token for token in tokens if token]
    # Some boards serialize a suffix first (``Jr., Gary Trent``).  Preserve the
    # suffix while putting that presentation dialect into NBA display-name order.
    if tokens and tokens[0] in _NAME_SUFFIXES:
        tokens = tokens[1:] + tokens[:1]
    return "".join(tokens)


def split_name_suffix(value: str | None) -> tuple[str, str]:
    """``(normalized name without its generational suffix, the suffix)``.

    Tokens are read as ``normalize_athlete_name`` reads them, so
    ``Bobby Portis Jr.``, ``Bobby Portis Jr`` and ``Jr., Bobby Portis`` all give
    ``("bobbyportis", "jr")``.  A name without a suffix gives an empty one.  The
    suffix is only ever a whole trailing name part, so a surname that happens to
    end in ``v`` or ``ii`` keeps its letters.
    """

    if not isinstance(value, str):
        return "", ""
    tokens = [
        token
        for token in (
            normalize_athlete_name(part) for part in value.replace("_", " ").replace(",", " ").split()
        )
        if token
    ]
    if len(tokens) > 1 and tokens[0] in _NAME_SUFFIXES:
        tokens = tokens[1:] + tokens[:1]
    if len(tokens) > 1 and tokens[-1] in _NAME_SUFFIXES:
        return "".join(tokens[:-1]), tokens[-1]
    return "".join(tokens), ""


#: Names of one player (suffix aside) that providers and the NBA catalog spell
#: differently and no rule can join, each group read in both directions because
#: either side may hold the short form.  A group is a full name, so it only ever
#: joins that one player's spellings, and it widens a posted name to a player of
#: the roster it was posted for only.  The first pairs are the ones seen in the
#: 2025-26 Odds API closing-line backfill (#437); ``python
#: scripts/backfill_closing_lines.py --re-resolve --dry-run`` lists the Odds API
#: names that still miss.  A name a provider posts differently for another
#: player is added here, with a test from the real pair.
NAME_VARIANTS: tuple[tuple[str, ...], ...] = (
    ("Nic Claxton", "Nicolas Claxton"),
    ("Herb Jones", "Herbert Jones"),
    ("Ron Holland", "Ronald Holland"),
    ("Vince Williams", "Vincent Williams"),
    ("Bub Carrington", "Carlton Carrington"),
    ("Moe Wagner", "Moritz Wagner"),
    ("Alex Sarr", "Alexandre Sarr"),
    ("Miles McBride", "Deuce McBride"),
    ("Luguentz Dort", "Lu Dort"),
    ("Hugo González", "Hugo González Peña"),
)

_VARIANT_BASE = {
    split_name_suffix(spelling)[0]: split_name_suffix(group[0])[0]
    for group in NAME_VARIANTS
    for spelling in group
}


def _identity_key(name: str | None) -> tuple[str, str]:
    """``(name without its suffix, suffix)``, nicknames folded to one spelling."""

    base, suffix = split_name_suffix(name)
    return _VARIANT_BASE.get(base, base), suffix


def _spelling_fits(posted: tuple[str, str], catalog_name: str | None) -> bool:
    """Whether a catalog name can be the player a posted name stands for.

    The names are the same once nicknames are folded and suffixes are set
    aside, and the suffixes do not name two different men (``Jr.`` and
    ``Sr.``).
    """

    base, suffix = posted
    catalog_base, catalog_suffix = _identity_key(catalog_name)
    return catalog_base == base and (not suffix or not catalog_suffix or suffix == catalog_suffix)


def catalog_athlete_matches(
    rows: Iterable[Mapping[str, Any]], name: str | None
) -> tuple[CanonicalAthlete, ...]:
    """Every season catalog row whose name matches one typed name.

    The comparison is ``normalize_athlete_name`` equality, so case,
    punctuation, and diacritics never decide a match and nothing fuzzier
    does.  Namesakes all match; a caller decides what to do with them.
    """

    target = normalize_athlete_name(name)
    if not target:
        return ()
    return tuple(
        CanonicalAthlete.from_row(row)
        for row in rows
        if normalize_athlete_name(row.get("display_name")) == target
    )


def match_catalog_athlete(rows: Iterable[Mapping[str, Any]], name: str | None) -> CanonicalAthlete | None:
    """Resolve one typed name to a season's canonical catalog row, or none.

    Matches as ``catalog_athlete_matches`` does.  Two rows with the same
    normalized name resolve to the one active for the season, then to the
    lowest canonical id, so the answer is stable.
    """

    matches = catalog_athlete_matches(rows, name)
    if not matches:
        return None
    return min(
        matches,
        key=lambda athlete: (
            not athlete.is_active_for_season,
            athlete.player_id,
        ),
    )


def normalize_team_abbreviation(value: str | None) -> str:
    """Normalize reviewed provider/NBA tricode dialects."""

    return canonical_nba_team_abbreviation(value)


def _provider_name(value: str | None) -> str:
    name = value.strip().casefold() if isinstance(value, str) else ""
    if not name:
        raise ValueError("mapping provider must be a non-empty string")
    return name


def _market_evidence(market: PlayerProjectionMarket) -> AthleteEvidence:
    """Return the athlete evidence one market carries, with its team."""

    if not isinstance(market, PlayerProjectionMarket):
        raise TypeError("market must be PlayerProjectionMarket")
    if market.athlete is None:
        raise ValueError("provider market has no athlete evidence")
    evidence = market.athlete
    if evidence.team is None and market.team is not None:
        evidence = AthleteEvidence(
            provider_id=evidence.provider_id,
            canonical_id=evidence.canonical_id,
            name=evidence.name,
            team=market.team,
        )
    return evidence


def _market_event_teams(market: PlayerProjectionMarket) -> tuple[TeamEvidence, ...]:
    event = market.event
    if event is None:
        return ()
    return tuple(team for team in (event.home_team, event.away_team) if team is not None)


@dataclass(frozen=True, slots=True)
class _CatalogIndex:
    """One season's catalog, indexed for exact lookups.

    ``by_name`` keeps catalog order under each normalized display name, so
    duplicate-name candidates are reported in the order the catalog lists
    them, exactly as a scan of the rows would.
    """

    by_name: Mapping[str, tuple[CanonicalAthlete, ...]]
    by_player_id: Mapping[int, Mapping[str, Any]]

    @classmethod
    def build(cls, rows: Sequence[Mapping[str, Any]]) -> _CatalogIndex:
        by_name: dict[str, list[CanonicalAthlete]] = {}
        by_player_id: dict[int, Mapping[str, Any]] = {}
        for row in rows:
            by_name.setdefault(normalize_athlete_name(row.get("display_name")), []).append(
                CanonicalAthlete.from_row(row)
            )
            by_player_id.setdefault(int(row["player_id"]), row)
        return cls(
            by_name={name: tuple(athletes) for name, athletes in by_name.items()},
            by_player_id=by_player_id,
        )


class _BoardReads:
    """Collaborator reads served once for the resolutions that share them.

    A fresh instance per ``resolve`` call reads exactly what that call needs.
    One instance across a board read is what lets every market of the board
    share one catalog read and one batched read of its mapping state.
    """

    def __init__(self, resolver: AthleteResolver) -> None:
        self._resolver = resolver
        self._catalogs: dict[str, _CatalogIndex] = {}
        self._mappings: dict[tuple[str, str], Mapping[str, Any] | None] = {}
        self._rejections: dict[tuple[str, str], Mapping[str, Any] | None] = {}

    def preload(self, identities: Iterable[tuple[str, str]]) -> None:
        """Read the mapping state of every identity in one statement each."""

        repository = self._resolver.mapping_repository
        if repository is None:
            return
        by_provider: dict[str, dict[str, None]] = {}
        for provider, provider_id in identities:
            if provider_id:
                by_provider.setdefault(_provider_name(provider), {})[provider_id] = None
        for provider, provider_ids in by_provider.items():
            mappings = repository.get_mappings(provider, provider_ids)
            rejections = repository.get_rejections(provider, provider_ids)
            for provider_id in provider_ids:
                stored_id = provider_id.strip()
                mapping = mappings.get(stored_id)
                rejection = rejections.get(stored_id)
                self._mappings[(provider, provider_id)] = None if mapping is None else mapping.to_dict()
                self._rejections[(provider, provider_id)] = None if rejection is None else rejection.to_dict()

    def catalog(self, season: str) -> _CatalogIndex:
        catalog = self._catalogs.get(season)
        if catalog is None:
            catalog = _CatalogIndex.build(self._resolver._catalog_rows(season))
            self._catalogs[season] = catalog
        return catalog

    def mapping(self, provider: str, provider_id: str) -> Mapping[str, Any] | None:
        key = (provider, provider_id)
        if key not in self._mappings:
            self._mappings[key] = self._resolver._get_mapping(provider, provider_id)
        return self._mappings[key]

    def rejection(self, provider: str, provider_id: str) -> Mapping[str, Any] | None:
        key = (provider, provider_id)
        if key not in self._rejections:
            self._rejections[key] = self._resolver._get_rejection(provider, provider_id)
        return self._rejections[key]


@dataclass(frozen=True, slots=True)
class BoardAthleteResolver:
    """One board read's view of an ``AthleteResolver``.

    It resolves exactly as the resolver does, from the catalog and mapping
    state read once for the board.
    """

    resolver: AthleteResolver
    reads: _BoardReads

    def resolve(
        self,
        provider: str,
        evidence: AthleteEvidence,
        season: str,
        *,
        observed_at: datetime | str | None = None,
        event_teams: Sequence[TeamEvidence] = (),
    ) -> AthleteResolution:
        return self.resolver.resolve(
            provider,
            evidence,
            season,
            observed_at=observed_at,
            event_teams=event_teams,
            reads=self.reads,
        )

    def resolve_market(
        self,
        market: PlayerProjectionMarket,
        season: str,
        *,
        observed_at: datetime | str | None = None,
    ) -> AthleteResolution:
        evidence = _market_evidence(market)
        return self.resolve(
            market.provider,
            evidence,
            season,
            observed_at=observed_at,
            event_teams=_market_event_teams(market),
        )


class AthleteResolver:
    """Resolve provider athlete evidence against one requested catalog season.

    A posted name the catalog has no exact row for is read against one roster:
    the athlete's team when the provider names it, otherwise the teams of the
    event the market was posted for.  A roster player fits when the names are
    the same once a generational suffix is set aside and ``NAME_VARIANTS`` are
    folded (``Robert Williams`` for ``Robert Williams III``, ``Alexandre Sarr``
    for ``Alex Sarr``).  The one player that fits is the candidate; two or more
    are ambiguous whatever their status, because the spelling is a guess and a
    guess is never taken between two players.  With no team and no event teams
    the name stays unmatched.  The evidence, and so every governance comparison
    and the recorded provider name, keeps what the provider posted.  Nothing
    else in this resolver applies aliases.
    """

    def __init__(
        self,
        catalog: Any,
        *,
        mapping_repository: Any | None = None,
    ) -> None:
        if not callable(getattr(catalog, "get_catalog", None)):
            raise TypeError("athlete catalog must expose get_catalog")
        self.catalog = catalog
        self.mapping_repository = mapping_repository

    def resolve(
        self,
        provider: str,
        evidence: AthleteEvidence,
        season: str,
        *,
        observed_at: datetime | str | None = None,
        event_teams: Sequence[TeamEvidence] = (),
        reads: _BoardReads | None = None,
    ) -> AthleteResolution:
        """Resolve one provider's typed athlete evidence for one season.

        ``observed_at`` is when the provider was read.  Resolution itself is a
        pure function of the evidence and the catalog, so the instant is only
        carried onto the result for the persistence seam to order it against
        decisions taken while the read was in flight.  ``event_teams`` are the
        teams of the market's game, the roster a name is read against when the
        evidence names no team; they are carried onto the result too.
        """

        event_teams = tuple(event_teams)
        resolution = self._resolve(provider, evidence, season, event_teams, reads or _BoardReads(self))
        resolution = replace(resolution, event_teams=event_teams)
        if observed_at is None:
            return resolution
        return replace(resolution, observed_at=observed_at)

    def _resolve(
        self,
        provider: str,
        evidence: AthleteEvidence,
        season: str,
        event_teams: tuple[TeamEvidence, ...],
        reads: _BoardReads,
    ) -> AthleteResolution:
        if not isinstance(evidence, AthleteEvidence):
            raise TypeError("evidence must be AthleteEvidence")
        canonical_season = validate_canonical_season(season)
        normalized_provider = _provider_name(provider)

        if not evidence.provider_id:
            return self._result(
                normalized_provider,
                evidence,
                canonical_season,
                MappingResolutionState.MISSING_IDENTITY,
                reason="missing_identity",
            )

        existing = reads.mapping(normalized_provider, evidence.provider_id)
        if existing is not None:
            try:
                state = MappingResolutionState(str(existing.get("mapping_state", "")))
            except ValueError:
                state = None
            if state is MappingResolutionState.MAPPING_CONFLICT:
                return self._result(
                    normalized_provider,
                    evidence,
                    canonical_season,
                    MappingResolutionState.MAPPING_CONFLICT,
                    reason="mapping_conflict",
                )
            if state in {
                MappingResolutionState.MANUAL_APPROVED,
                MappingResolutionState.MANUAL_OVERRIDE,
            } and bool(existing.get("is_active", True)):
                if self._manual_evidence_conflicts(existing, evidence):
                    # Operator precedence protects a governed mapping from
                    # automatic overwrite; it does not assert the identity for
                    # evidence the operator never reviewed.
                    return self._result(
                        normalized_provider,
                        evidence,
                        canonical_season,
                        MappingResolutionState.MAPPING_CONFLICT,
                        reason="manual_mapping_conflict",
                    )
                canonical = self._canonical_from_mapping(existing, canonical_season)
                return self._result(
                    normalized_provider,
                    evidence,
                    canonical_season,
                    state,
                    canonical=canonical,
                    reason=state.value,
                )

        rejection = reads.rejection(normalized_provider, evidence.provider_id)
        if rejection is not None and bool(rejection.get("is_active", True)):
            return self._result(
                normalized_provider,
                evidence,
                canonical_season,
                MappingResolutionState.REJECTED,
                reason="rejected",
            )

        if not evidence.name:
            return self._result(
                normalized_provider,
                evidence,
                canonical_season,
                MappingResolutionState.UNMATCHED,
                reason="missing_name",
            )

        catalog = reads.catalog(canonical_season)
        all_matches = catalog.by_name.get(normalize_athlete_name(evidence.name), ())
        if not all_matches:
            all_matches = self._roster_fits(catalog, evidence, event_teams)
            if len(all_matches) > 1:
                return self._result(
                    normalized_provider,
                    evidence,
                    canonical_season,
                    MappingResolutionState.AMBIGUOUS,
                    candidates=all_matches,
                    reason="duplicate_name",
                )
        active_matches = tuple(athlete for athlete in all_matches if athlete.is_active_for_season)
        if not active_matches:
            # An established claim is resolved by its canonical player ID, not
            # by the label either side currently prints, so the order is: an
            # exact label naming a different athlete, then a provider name that
            # no longer agrees with the observed one, then the claimed row --
            # retained while it is active for the season, withdrawn once the
            # catalog only lists it as inactive.
            claimed_player_id = self._claimed_player_id(existing)
            if claimed_player_id is not None:
                mismatched = tuple(
                    athlete for athlete in all_matches if athlete.player_id != claimed_player_id
                )
                if mismatched or self._provider_name_changed(existing, evidence):
                    return self._result(
                        normalized_provider,
                        evidence,
                        canonical_season,
                        MappingResolutionState.MAPPING_CONFLICT,
                        # One exactly matching athlete is the candidate the
                        # operator has to weigh against the claim; several
                        # equally exact ones name none of them.
                        canonical=(mismatched[0] if len(mismatched) == 1 else None),
                        candidates=mismatched,
                        reason="mapping_conflict",
                    )
                claimed = self._catalog_athlete(catalog, claimed_player_id, canonical_season)
                if claimed is not None and claimed.is_active_for_season:
                    if self._team_conflicts(evidence.team, claimed):
                        # Preserving the canonical ID across a label change never
                        # bypasses team validation: provider team evidence that
                        # disagrees with the requested season's canonical row is a
                        # conflict for an operator, not an automatic mapping.
                        return self._result(
                            normalized_provider,
                            evidence,
                            canonical_season,
                            MappingResolutionState.MAPPING_CONFLICT,
                            canonical=claimed,
                            candidates=(claimed,),
                            reason="mapping_conflict",
                        )
                    return self._result(
                        normalized_provider,
                        evidence,
                        canonical_season,
                        MappingResolutionState.AUTO,
                        canonical=claimed,
                        candidates=(claimed,),
                        reason="retained_canonical_identity",
                    )
                if claimed is not None:
                    # The catalog still lists the claimed athlete, only as
                    # inactive for this season, whatever it now calls the row.
                    return self._result(
                        normalized_provider,
                        evidence,
                        canonical_season,
                        MappingResolutionState.INACTIVE_ONLY,
                        candidates=(claimed,),
                        reason="inactive_only",
                    )
                # The catalog no longer lists the claimed athlete at all for
                # this season, while the provider still reports the name the
                # claim was established on.  Nothing supports comparing the
                # identity any more, so the claim is withdrawn as unmatched
                # rather than retained -- and the athlete that disappeared is
                # named as the observation's candidate, which is what tells an
                # operator this unmatched evidence withdrew a claim instead of
                # simply matching nothing.
                return self._result(
                    normalized_provider,
                    evidence,
                    canonical_season,
                    MappingResolutionState.UNMATCHED,
                    candidates=self._absent_claim_candidates(existing, canonical_season),
                    reason="claimed_athlete_absent",
                )
            state = MappingResolutionState.INACTIVE_ONLY if all_matches else MappingResolutionState.UNMATCHED
            return self._result(
                normalized_provider,
                evidence,
                canonical_season,
                state,
                candidates=all_matches,
                reason=state.value,
            )
        if len(active_matches) != 1:
            return self._result(
                normalized_provider,
                evidence,
                canonical_season,
                MappingResolutionState.AMBIGUOUS,
                candidates=active_matches,
                reason="duplicate_name",
            )

        candidate = active_matches[0]
        if self._team_conflicts(evidence.team, candidate):
            state = MappingResolutionState.TEAM_CONFLICT
            if self._existing_auto_conflicts(existing, evidence, candidate):
                state = MappingResolutionState.MAPPING_CONFLICT
            return self._result(
                normalized_provider,
                evidence,
                canonical_season,
                state,
                canonical=candidate,
                candidates=active_matches,
                reason=state.value,
            )

        if self._existing_auto_conflicts(existing, evidence, candidate):
            return self._result(
                normalized_provider,
                evidence,
                canonical_season,
                MappingResolutionState.MAPPING_CONFLICT,
                canonical=candidate,
                candidates=active_matches,
                reason="mapping_conflict",
            )

        return self._result(
            normalized_provider,
            evidence,
            canonical_season,
            MappingResolutionState.AUTO,
            canonical=candidate,
            candidates=active_matches,
            reason="exact_normalized_name",
        )

    def resolve_market(
        self,
        market: PlayerProjectionMarket,
        season: str,
        *,
        observed_at: datetime | str | None = None,
    ) -> AthleteResolution:
        """Resolve the athlete evidence carried by one normalized market."""

        evidence = _market_evidence(market)
        return self.resolve(
            market.provider,
            evidence,
            season,
            observed_at=observed_at,
            event_teams=_market_event_teams(market),
        )

    def for_board(self, season: str, identities: Iterable[tuple[str, str]]) -> BoardAthleteResolver:
        """Return this resolver's view of one board read.

        A board names hundreds of markets against one catalog season and one
        mapping state, so the view reads the catalog once, reads the mapping
        and rejection state of every named identity once, and serves every
        market from those reads.  Resolution stays a pure function of the
        evidence and the catalog; only how often the catalog is read changes.
        """

        reads = _BoardReads(self)
        reads.preload(identities)
        return BoardAthleteResolver(self, reads)

    def _catalog_rows(self, season: str) -> Sequence[Mapping[str, Any]]:
        try:
            rows = self.catalog.get_catalog(season, active_only=False)
        except SQLAlchemyError as exc:
            raise AthleteMappingPersistenceError(DEFAULT_MAPPING_FAILURE_SUMMARY) from exc
        return tuple(rows or ())

    def _get_mapping(self, provider: str, provider_id: str) -> Mapping[str, Any] | None:
        if self.mapping_repository is None:
            return None
        record = self.mapping_repository.get_mapping(provider, provider_id)
        return None if record is None else record.to_dict()

    def _get_rejection(self, provider: str, provider_id: str) -> Mapping[str, Any] | None:
        if self.mapping_repository is None:
            return None
        record = self.mapping_repository.get_rejection(provider, provider_id)
        return None if record is None else record.to_dict()

    @classmethod
    def _roster_fits(
        cls,
        catalog: _CatalogIndex,
        evidence: AthleteEvidence,
        event_teams: tuple[TeamEvidence, ...],
    ) -> tuple[CanonicalAthlete, ...]:
        """The catalog players a posted name can stand for on its own roster."""

        roster = (evidence.team,) if evidence.team is not None else event_teams
        if not roster:
            return ()
        posted = _identity_key(evidence.name)
        return tuple(
            athlete
            for athletes in catalog.by_name.values()
            for athlete in athletes
            if any(cls._team_agrees(team, athlete) for team in roster)
            and _spelling_fits(posted, athlete.display_name)
        )

    @staticmethod
    def _team_agrees(
        provider_team: TeamEvidence | None,
        canonical: CanonicalAthlete,
    ) -> bool | None:
        """Whether provider team evidence names the canonical row's team.

        ``None`` when the two share no comparable fact.
        """

        if provider_team is None:
            return None
        # An agreed canonical ID is the strongest typed team evidence.  Text
        # labels may differ by provider, so only compare them when no IDs are
        # available to establish identity.
        if provider_team.canonical_id is not None and canonical.team_id is not None:
            return provider_team.canonical_id == canonical.team_id
        # When both sides state a tricode, the tricodes alone decide: a provider
        # may spell the full name ("Detroit Pistons") where the catalog stores
        # the nickname ("Pistons").  A full NBA team name counts as its tricode.
        provider_tricode = provider_team.abbreviation or NBA_TEAM_FULL_NAME_TO_TRICODE.get(
            provider_team.name or ""
        )
        if provider_tricode and canonical.team_abbreviation:
            return normalize_team_abbreviation(provider_tricode) == normalize_team_abbreviation(
                canonical.team_abbreviation
            )
        if provider_team.name and canonical.team_name:
            return normalize_athlete_name(provider_team.name) == normalize_athlete_name(canonical.team_name)
        return None

    @classmethod
    def _team_conflicts(
        cls,
        provider_team: TeamEvidence | None,
        canonical: CanonicalAthlete,
    ) -> bool:
        return cls._team_agrees(provider_team, canonical) is False

    @staticmethod
    def _asserts_automatic_claim(existing: Mapping[str, Any] | None) -> bool:
        """Report whether a mapping row still asserts an automatic claim.

        An active automatic mapping does.  So does one withdrawn from
        comparisons because the catalog only lists its athlete as inactive for
        the requested season, because the catalog named two equally exact
        athletes and the board could not choose, or because the catalog stopped
        listing the claimed athlete at all: every withdrawal suspends the
        claim rather than retracting it, so the identity still belongs to the
        canonical athlete it was mapped to, and a later observation naming a
        different athlete under the same provider ID is still a conflict rather
        than a silent remap.
        """

        if not existing:
            return False
        state = str(existing.get("mapping_state", ""))
        if state in WITHDRAWN_CLAIM_STATES:
            return True
        return state == MappingResolutionState.AUTO.value and bool(existing.get("is_active", False))

    @classmethod
    def _existing_auto_conflicts(
        cls,
        existing: Mapping[str, Any] | None,
        evidence: AthleteEvidence,
        candidate: CanonicalAthlete,
    ) -> bool:
        """Report whether an established mapping disagrees with this candidate.

        Team evidence is judged by ``_team_conflicts`` against the candidate
        for the *requested* season, never against the team a mapping recorded
        for an earlier season, so a player who legitimately changes teams
        between seasons is not read as conflicting evidence.
        """

        if not cls._asserts_automatic_claim(existing):
            return False
        previous_player_id = existing.get("canonical_player_id")
        if previous_player_id is not None:
            # The canonical player ID is the identity.  When it still agrees,
            # a changed official display name is a relabeling of the same NBA
            # player rather than disagreeing evidence.
            return int(previous_player_id) != candidate.player_id
        previous_name = existing.get("provider_name")
        return bool(
            previous_name
            and evidence.name
            and normalize_athlete_name(previous_name) != normalize_athlete_name(evidence.name)
        )

    @staticmethod
    def _manual_evidence_conflicts(
        existing: Mapping[str, Any],
        evidence: AthleteEvidence,
    ) -> bool:
        """Report whether the provider identity changed under a manual mapping.

        An operator approves *this provider identity* as *this canonical
        athlete* on the evidence they reviewed.  When the provider later
        reports a different athlete under the same ID -- a reused or reassigned
        identity such as Nikola/DEN becoming LeBron/LAL -- the approval no
        longer covers the evidence, so the identity fails closed rather than
        lending the operator's decision to an athlete nobody reviewed.

        Only provider-side facts are compared, and only when both sides carry
        one, so an approval recorded without evidence is never second-guessed
        and a deliberate override to a differently named canonical athlete is
        not read as a conflict.

        Team evidence is judged at the strongest tier both sides recorded:
        identities first -- the canonical team ID and the provider's own team
        ID -- then the abbreviation, then the team name.  A disagreement at any
        comparable identity is a conflict, and agreement there makes a differing
        label a presentation difference rather than a changed athlete.
        """

        previous_name = existing.get("provider_name")
        if (
            previous_name
            and evidence.name
            and normalize_athlete_name(previous_name) != normalize_athlete_name(evidence.name)
        ):
            return True
        team = evidence.team
        if team is None:
            return False
        team_identities = [
            (existing.get("provider_team_canonical_id"), team.canonical_id),
            (existing.get("provider_team_id"), team.provider_id),
        ]
        comparable = [
            (str(previous).strip(), str(current).strip())
            for previous, current in team_identities
            if previous is not None and current is not None
        ]
        if comparable:
            return any(previous != current for previous, current in comparable)
        previous_abbreviation = existing.get("provider_team_abbreviation")
        if previous_abbreviation and team.abbreviation:
            return normalize_team_abbreviation(previous_abbreviation) != normalize_team_abbreviation(
                team.abbreviation
            )
        previous_team_name = existing.get("provider_team_name")
        if previous_team_name and team.name:
            return normalize_athlete_name(previous_team_name) != normalize_athlete_name(team.name)
        return False

    @classmethod
    def _claimed_player_id(cls, existing: Mapping[str, Any] | None) -> int | None:
        """Return the canonical player an established claim still names.

        Official display names change (suffixes, legal names, spellings) on
        both the catalog and the provider side, so the claim is read from the
        stable canonical player ID rather than from either label.
        """

        if not cls._asserts_automatic_claim(existing):
            return None
        player_id = existing.get("canonical_player_id")
        return None if player_id is None else int(player_id)

    @staticmethod
    def _absent_claim_candidates(
        existing: Mapping[str, Any] | None,
        season: str,
    ) -> tuple[CanonicalAthlete, ...]:
        """Name the claimed athlete the requested season no longer lists.

        The facts come from the mapping row rather than the catalog, because
        the catalog is exactly what stopped carrying them.  The candidate is
        recorded as not active for the season: it is not a row an operator can
        approve as it stands, it is the claim this observation withdrew.
        """

        existing = existing or {}
        player_id = existing.get("canonical_player_id")
        if player_id is None:
            return ()
        return (
            CanonicalAthlete(
                season=str(existing.get("season") or season),
                player_id=int(player_id),
                display_name=str(existing.get("canonical_name") or ""),
                roster_status="absent",
                is_active=False,
                is_active_for_season=False,
                team_id=(
                    None if existing.get("canonical_team_id") is None else int(existing["canonical_team_id"])
                ),
                team_name=existing.get("canonical_team_name"),
                team_abbreviation=existing.get("canonical_team_abbreviation"),
            ),
        )

    @staticmethod
    def _catalog_athlete(
        catalog: _CatalogIndex,
        player_id: int,
        season: str,
    ) -> CanonicalAthlete | None:
        """Read one canonical athlete out of the requested season's catalog.

        The facts come from the catalog row, so the current official name and
        the row's activity for this season are both what the catalog says now.
        """

        row = catalog.by_player_id.get(player_id)
        if row is None:
            return None
        return CanonicalAthlete.from_row({**row, "season": season})

    @staticmethod
    def _provider_name_changed(
        existing: Mapping[str, Any] | None,
        evidence: AthleteEvidence,
    ) -> bool:
        """Report whether the provider stopped reporting the observed name.

        Retaining a canonical identity through a catalog rename is only safe
        while the provider still names the athlete we observed under that ID.
        Once the provider reports a different name that matches nothing active,
        the identity may have been reused, so it fails closed instead.
        """

        previous_name = (existing or {}).get("provider_name")
        return bool(
            previous_name
            and evidence.name
            and normalize_athlete_name(previous_name) != normalize_athlete_name(evidence.name)
        )

    @staticmethod
    def _canonical_from_mapping(mapping: Mapping[str, Any], season: str) -> CanonicalAthlete | None:
        player_id = mapping.get("canonical_player_id")
        if player_id is None:
            return None
        return CanonicalAthlete(
            season=str(mapping.get("season") or season),
            player_id=int(player_id),
            display_name=str(mapping.get("canonical_name") or ""),
            roster_status="active",
            is_active=True,
            is_active_for_season=True,
            team_id=(None if mapping.get("canonical_team_id") is None else int(mapping["canonical_team_id"])),
            team_name=mapping.get("canonical_team_name"),
            team_abbreviation=mapping.get("canonical_team_abbreviation"),
        )

    @staticmethod
    def _result(
        provider: str,
        evidence: AthleteEvidence,
        season: str,
        state: MappingResolutionState,
        *,
        canonical: CanonicalAthlete | None = None,
        candidates: Sequence[CanonicalAthlete] = (),
        reason: str | None = None,
    ) -> AthleteResolution:
        return AthleteResolution(
            provider=provider,
            provider_evidence=evidence,
            season=season,
            state=state,
            canonical_athlete=canonical,
            candidates=tuple(candidates),
            reason=reason,
        )


__all__ = [
    "CLAIMING_MAPPING_STATES",
    "NAME_VARIANTS",
    "WITHDRAWN_CLAIM_STATES",
    "AthleteResolution",
    "AthleteResolver",
    "BoardAthleteResolver",
    "CanonicalAthlete",
    "MappingResolutionState",
    "catalog_athlete_matches",
    "match_catalog_athlete",
    "normalize_athlete_name",
    "split_name_suffix",
]
