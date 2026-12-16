"""Validate a pushed Minutes Slate document (crf04/statsplus#534).

:func:`validate_minutes_slate` checks an untrusted JSON value against every
rule of the contract (``docs/contracts/minutes-slates.md`` in
crf04/statsplus) and returns it unchanged, or raises an ``invalid_input``
whose ``details.path`` names the first failing field, such as
``teams.CHI.scenarios[1].players[0].lo``.  Unknown keys are refused.  A path
is built from contract names, indexes and validated tricodes only, never from
other caller text.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

from app.domain.nba_teams import NBA_TEAM_TRICODES
from app.errors import InvalidInputError

MAX_GAMES = 20
MAX_TEAMS = 30
MAX_QUESTIONABLE = 5
MAX_PLAYERS = 25
MAX_FLAGS = 120
MAX_SWINGS = 60
MAX_OUT = 25
MAX_REASON = 120
# Last-five minutes describe a recent absence only.
MAX_MISSED_WITH_L5 = 6
MAX_NAME = 80
MAX_WHY = 600
MAX_MINUTES = 60
MAX_ACTUAL = 70
MAX_COUNT = 1_000_000
MAX_MAGNITUDE = 1_000

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

_DOCUMENT_KEYS = frozenset({"date", "updated_at", "finished", "games", "teams", "flags", "swings", "score"})
_GAME_KEYS = frozenset({"away", "home", "tip_at"})
_TEAM_KEYS = frozenset({"questionable", "happened", "scenarios"})
_OUT_KEYS = frozenset({"name", "reason", "missed", "l5"})
_SCENARIO_KEYS = frozenset({"if", "players"})
_PLAYER_KEYS = frozenset({"name", "start", "min", "lo", "hi", "changed", "l5", "why"})
_FLAG_KEYS = frozenset({"team", "name", "min", "l5", "gap", "why", "changed"})
_SWING_KEYS = frozenset({"team", "out", "gainers"})
_GAINER_KEYS = frozenset({"name", "from", "to"})
_SCORE_KEYS = frozenset({"players", "read", "l5", "flags", "flag_hits"})


def parse_slate_date(value: Any, path: str = "date") -> date:
    """A ``YYYY-MM-DD`` calendar date, or ``invalid_input`` naming ``path``."""
    if not isinstance(value, str) or _DATE.fullmatch(value) is None:
        raise _refuse(path, "must be a YYYY-MM-DD date")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise _refuse(path, "must be a valid date") from error


def validate_minutes_slate(document: Any) -> dict[str, Any]:
    """Return ``document`` when it is a valid Minutes Slate, else raise ``invalid_input``."""
    body = _object(document, "body", _DOCUMENT_KEYS)
    parse_slate_date(body["date"])
    _timestamp(body["updated_at"], "updated_at")
    finished = _boolean(body["finished"], "finished")
    _games(body["games"])
    questionable = _teams(body["teams"], finished)
    _flags(body["flags"])
    _swings(body["swings"], questionable)
    _score(body["score"], finished)
    return document


def _games(value: Any) -> None:
    previous: datetime | None = None
    untimed = False
    for index, game in enumerate(_list(value, "games", MAX_GAMES)):
        path = f"games[{index}]"
        game = _object(game, path, _GAME_KEYS)
        _tricode(game["away"], f"{path}.away")
        _tricode(game["home"], f"{path}.home")
        if game["tip_at"] is None:
            untimed = True
            continue
        tip = _timestamp(game["tip_at"], f"{path}.tip_at")
        # Sorted by tip: an untimed game sorts after every timed one.
        if untimed or (previous is not None and tip < previous):
            raise _refuse(f"{path}.tip_at", "must not be earlier than the game before it")
        previous = tip


def _teams(value: Any, finished: bool) -> dict[str, list[str]]:
    if not isinstance(value, Mapping):
        raise _refuse("teams", "must be an object")
    if len(value) > MAX_TEAMS:
        raise _refuse("teams", f"must have at most {MAX_TEAMS} keys")
    questionable_by_team = {}
    for tricode, team in value.items():
        if tricode not in NBA_TEAM_TRICODES:
            raise _refuse("teams", "keys must be NBA tricodes")
        questionable_by_team[tricode] = _team(team, f"teams.{tricode}", finished)
    return questionable_by_team


def _team(value: Any, path: str, finished: bool) -> list[str]:
    team = _object(value, path, _TEAM_KEYS, optional=frozenset({"out"}))
    questionable = _list(team["questionable"], f"{path}.questionable", MAX_QUESTIONABLE)
    for index, name in enumerate(questionable):
        _name(name, f"{path}.questionable[{index}]")
        if name in questionable[:index]:
            raise _refuse(f"{path}.questionable[{index}]", "must not repeat a name")

    scenarios = _list(team["scenarios"], f"{path}.scenarios", 2 ** len(questionable))
    if len(scenarios) != 2 ** len(questionable):
        raise _refuse(f"{path}.scenarios", f"must have exactly {2 ** len(questionable)} entries")
    seen_cases = set()
    playing: set[str] = set()
    for index, scenario in enumerate(scenarios):
        scenario_path = f"{path}.scenarios[{index}]"
        scenario = _object(scenario, scenario_path, _SCENARIO_KEYS)
        case = _case(scenario["if"], f"{scenario_path}.if", questionable)
        if index == 0 and not all(case):
            raise _refuse(f"{scenario_path}.if", "must have every questionable player playing")
        if case in seen_cases:
            raise _refuse(f"{scenario_path}.if", "must not repeat another scenario's case")
        seen_cases.add(case)
        for player_index, player in enumerate(
            _list(scenario["players"], f"{scenario_path}.players", MAX_PLAYERS)
        ):
            _player(player, f"{scenario_path}.players[{player_index}]")
            if player["min"] > 0:
                playing.add(player["name"])

    happened = team["happened"]
    if happened is not None:
        if not finished or not questionable:
            raise _refuse(f"{path}.happened", "must be null until finished and when questionable is empty")
        if not _is_integer(happened) or not 0 <= happened < len(scenarios):
            raise _refuse(f"{path}.happened", "must be an index into scenarios or null")
    if "out" in team:
        _out(team["out"], f"{path}.out", set(questionable) | playing)
    return questionable


def _out(value: Any, path: str, read: set[str]) -> None:
    """Players ruled out (crf04/statsplus#545): optional, absent on older documents.

    ``read`` holds the team's questionable players and everyone read above 0
    minutes in any scenario; none of them is out.
    """
    names: set[str] = set()
    for index, entry in enumerate(_list(value, path, MAX_OUT)):
        entry_path = f"{path}[{index}]"
        entry = _object(entry, entry_path, _OUT_KEYS)
        name = _name(entry["name"], f"{entry_path}.name")
        if name in names:
            raise _refuse(f"{entry_path}.name", "must not repeat a name")
        if name in read:
            raise _refuse(f"{entry_path}.name", "must not be questionable or read to play")
        names.add(name)
        if _text(entry["reason"], f"{entry_path}.reason", MAX_REASON).startswith("G League"):
            raise _refuse(f"{entry_path}.reason", "must not be a G League assignment")
        missed = entry["missed"]
        if missed is not None:
            _count(missed, f"{entry_path}.missed")
        if entry["l5"] is not None:
            if missed is None or missed > MAX_MISSED_WITH_L5:
                raise _refuse(
                    f"{entry_path}.l5", f"must be null unless missed is {MAX_MISSED_WITH_L5} or fewer"
                )
            _number(entry["l5"], f"{entry_path}.l5", MAX_MINUTES)


def _case(value: Any, path: str, questionable: list[str]) -> tuple[bool, ...]:
    if not isinstance(value, Mapping):
        raise _refuse(path, "must be an object")
    if set(value) != set(questionable):
        raise _refuse(path, "must have exactly the questionable names")
    for name in questionable:
        if not isinstance(value[name], bool):
            raise _refuse(path, "values must be true or false")
    return tuple(value[name] for name in questionable)


def _player(value: Any, path: str) -> None:
    player = _object(value, path, _PLAYER_KEYS, optional=frozenset({"actual"}))
    _name(player["name"], f"{path}.name")
    _boolean(player["start"], f"{path}.start")
    _boolean(player["changed"], f"{path}.changed")
    low = _number(player["lo"], f"{path}.lo", MAX_MINUTES)
    minutes = _number(player["min"], f"{path}.min", MAX_MINUTES)
    high = _number(player["hi"], f"{path}.hi", MAX_MINUTES)
    if low > minutes:
        raise _refuse(f"{path}.lo", "must not exceed min")
    if minutes > high:
        raise _refuse(f"{path}.hi", "must not be below min")
    if player["l5"] is not None:
        _number(player["l5"], f"{path}.l5", MAX_MINUTES)
    _text(player["why"], f"{path}.why", MAX_WHY)
    if player.get("actual") is not None:
        _number(player["actual"], f"{path}.actual", MAX_ACTUAL)


def _flags(value: Any) -> None:
    for index, flag in enumerate(_list(value, "flags", MAX_FLAGS)):
        path = f"flags[{index}]"
        flag = _object(flag, path, _FLAG_KEYS, optional=frozenset({"actual"}))
        _tricode(flag["team"], f"{path}.team")
        _name(flag["name"], f"{path}.name")
        for key in ("min", "l5", "gap"):
            _number(flag[key], f"{path}.{key}")
        _text(flag["why"], f"{path}.why", MAX_WHY)
        _boolean(flag["changed"], f"{path}.changed")
        if flag.get("actual") is not None:
            _number(flag["actual"], f"{path}.actual")


def _swings(value: Any, questionable: Mapping[str, list[str]]) -> None:
    for index, swing in enumerate(_list(value, "swings", MAX_SWINGS)):
        path = f"swings[{index}]"
        swing = _object(swing, path, _SWING_KEYS)
        team = _tricode(swing["team"], f"{path}.team")
        if not isinstance(swing["out"], str) or swing["out"] not in questionable.get(team, ()):
            raise _refuse(f"{path}.out", "must name one of the team's questionable players")
        for gainer_index, gainer in enumerate(_list(swing["gainers"], f"{path}.gainers")):
            gainer_path = f"{path}.gainers[{gainer_index}]"
            gainer = _object(gainer, gainer_path, _GAINER_KEYS)
            _name(gainer["name"], f"{gainer_path}.name")
            _number(gainer["from"], f"{gainer_path}.from")
            _number(gainer["to"], f"{gainer_path}.to")


def _score(value: Any, finished: bool) -> None:
    if value is None:
        return
    if not finished:
        raise _refuse("score", "must be null until finished")
    score = _object(value, "score", _SCORE_KEYS)
    _count(score["players"], "score.players")
    for key in ("read", "l5"):
        if score[key] is not None:
            _number(score[key], f"score.{key}")
    flags = _count(score["flags"], "score.flags")
    if _count(score["flag_hits"], "score.flag_hits") > flags:
        raise _refuse("score.flag_hits", "must not exceed flags")


# --- primitives ------------------------------------------------------------------


def _refuse(path: str, problem: str) -> InvalidInputError:
    return InvalidInputError(f"{path} {problem}.", public_details={"path": path})


def _object(
    value: Any, path: str, required: frozenset[str], *, optional: frozenset[str] = frozenset()
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _refuse(path, "must be an object")
    if set(value) - required - optional:
        raise _refuse(path, "has unknown keys")
    missing = sorted(required - set(value))
    if missing:
        raise _refuse(f"{path}.{missing[0]}" if path != "body" else missing[0], "is required")
    return value


def _list(value: Any, path: str, maximum: int | None = None) -> list[Any]:
    if not isinstance(value, list):
        raise _refuse(path, "must be a list")
    if maximum is not None and len(value) > maximum:
        raise _refuse(path, f"must have at most {maximum} entries")
    return value


def _text(value: Any, path: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise _refuse(path, "must be a string")
    if len(value) > maximum:
        raise _refuse(path, f"must be at most {maximum} characters")
    return value


def _name(value: Any, path: str) -> str:
    if not _text(value, path, MAX_NAME):
        raise _refuse(path, "must not be empty")
    return value


def _tricode(value: Any, path: str) -> str:
    if not isinstance(value, str) or value not in NBA_TEAM_TRICODES:
        raise _refuse(path, "must be an NBA tricode")
    return value


def _boolean(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        raise _refuse(path, "must be true or false")
    return value


def _is_integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _count(value: Any, path: str) -> int:
    if not _is_integer(value) or not 0 <= value <= MAX_COUNT:
        raise _refuse(path, f"must be an integer between 0 and {MAX_COUNT}")
    return value


def _number(value: Any, path: str, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _refuse(path, "must be a number")
    if not -MAX_MAGNITUDE <= value <= MAX_MAGNITUDE:  # also refuses NaN and infinities
        raise _refuse(path, f"must be between -{MAX_MAGNITUDE} and {MAX_MAGNITUDE}")
    if maximum is not None and not 0 <= value <= maximum:
        raise _refuse(path, f"must be between 0 and {maximum}")
    return value


# The one form build.py writes; anything else Python would read is refused so the
# web decoder can match it exactly.
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-](?:[01]\d|2[0-3]):[0-5]\d")


def _timestamp(value: Any, path: str) -> datetime:
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        raise _refuse(path, "must be a timestamp like 2026-12-10T11:42:00-05:00")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise _refuse(path, "must be a timestamp like 2026-12-10T11:42:00-05:00") from error
    return parsed
