"""The Minutes Slate validator (crf04/statsplus#534): one refusal per contract rule.

Each case breaks one field of a valid document and asserts the exact
``details.path`` the refusal names.
"""

from __future__ import annotations

import pytest

from app.domain.minutes_slate import validate_minutes_slate
from app.errors import InvalidInputError
from tests.support.minutes_slate import minutes_slate


def _chi(document):
    return document["teams"]["CHI"]


def _set(*path_and_value):
    *path, value = path_and_value

    def mutate(document):
        target = document
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return mutate


def _delete(*path):
    def mutate(document):
        target = document
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]

    return mutate


def _two_questionable(document):
    chi = _chi(document)
    chi["questionable"] = ["Norman Powell", "Coby White"]
    chi["happened"] = None
    player = chi["scenarios"][0]["players"][0]
    chi["scenarios"] = [
        {"if": {"Norman Powell": True, "Coby White": True}, "players": [player]},
        {"if": {"Norman Powell": False, "Coby White": True}, "players": [player]},
        {"if": {"Norman Powell": True, "Coby White": False}, "players": [player]},
        {"if": {"Norman Powell": True, "Coby White": False}, "players": [player]},
    ]


def _out_overlap(where):
    """Name an out player who is questionable only, or read above 0 in one scenario only."""

    def mutate(document):
        chi = _chi(document)
        first, last = chi["scenarios"][0]["players"], chi["scenarios"][1]["players"]
        if where == "questionable":  # Powell is in no scenario's roster, only in `questionable`
            chi["scenarios"][0]["players"] = [p for p in first if p["name"] != "Norman Powell"]
            name = "Norman Powell"
        else:
            name = "Coby White"
            (first if where == "first-scenario" else last).append(
                {**first[0], "name": name, "min": 8.0, "lo": 2.0}
            )
        chi["out"][0]["name"] = name

    return mutate


REFUSALS = [
    # document
    pytest.param(lambda d: d.clear() or d.update(x=1), "body", id="unknown-top-key"),
    pytest.param(_delete("swings"), "swings", id="missing-top-key"),
    pytest.param(_set("date", "2026-02-30"), "date", id="date-not-a-day"),
    pytest.param(_set("date", "12/10/2026"), "date", id="date-format"),
    pytest.param(_set("updated_at", "2026-12-10T11:42:00"), "updated_at", id="updated-at-no-offset"),
    # Only the form build.py writes: YYYY-MM-DDTHH:MM:SS±HH:MM.
    pytest.param(_set("updated_at", "2026-12-10T11:42:00Z"), "updated_at", id="updated-at-zulu"),
    pytest.param(
        _set("updated_at", "2026-12-10T11:42:00-0500"), "updated_at", id="updated-at-compact-offset"
    ),
    pytest.param(_set("updated_at", "2026-12-10T11:42-05:00"), "updated_at", id="updated-at-no-seconds"),
    pytest.param(
        _set("updated_at", "2026-12-10T11:42.5-05:00"), "updated_at", id="updated-at-fractional-minute"
    ),
    pytest.param(
        _set("updated_at", "2026-12-10T11:42:00.5-05:00"), "updated_at", id="updated-at-fractional-second"
    ),
    pytest.param(
        _set("updated_at", "2026-12-10T11:42:00+00:00:00.5"), "updated_at", id="updated-at-second-offset"
    ),
    pytest.param(_set("updated_at", "2026-W50-4T11:42:00-05:00"), "updated_at", id="updated-at-week-date"),
    pytest.param(_set("updated_at", "2026-12-10 11:42:00-05:00"), "updated_at", id="updated-at-space"),
    pytest.param(_set("updated_at", "2026-12-10T25:42:00-05:00"), "updated_at", id="updated-at-hour-25"),
    pytest.param(
        _set("updated_at", "2026-12-10T11:42:00-05:60"), "updated_at", id="updated-at-offset-minute-60"
    ),
    pytest.param(_set("updated_at", "2026-12-10T11:42:00+24:00"), "updated_at", id="updated-at-offset-24h"),
    pytest.param(
        _set("games", 0, "tip_at", "2026-12-10T19:00:00-0500"), "games[0].tip_at", id="tip-compact-offset"
    ),
    pytest.param(_set("finished", 1), "finished", id="finished-not-bool"),
    # games
    pytest.param(
        _set("games", [{"away": "NYK", "home": "CHA", "tip_at": None}] * 21), "games", id="games-cap"
    ),
    pytest.param(_set("games", 0, "home", "XXX"), "games[0].home", id="game-tricode"),
    pytest.param(_set("games", 0, "home", []), "games[0].home", id="game-tricode-unhashable"),
    pytest.param(_set("flags", 0, "team", {}), "flags[0].team", id="flag-tricode-unhashable"),
    pytest.param(_set("games", 0, "tip_at", "7pm"), "games[0].tip_at", id="tip-format"),
    pytest.param(
        _set("games", 1, "tip_at", "2026-12-10T18:00:00-05:00"), "games[1].tip_at", id="games-unsorted"
    ),
    pytest.param(_set("games", 0, "tip_at", None), "games[1].tip_at", id="untimed-before-timed"),
    pytest.param(_set("games", 0, "venue", "Spectrum"), "games[0]", id="game-unknown-key"),
    # teams
    pytest.param(_set("teams", "CHX", _chi(minutes_slate())), "teams", id="team-key-tricode"),
    pytest.param(
        _set("teams", "CHI", "questionable", ["a", "b", "c", "d", "e", "f"]),
        "teams.CHI.questionable",
        id="questionable-cap",
    ),
    pytest.param(
        _set("teams", "CHI", "questionable", ["Norman Powell", "Norman Powell"]),
        "teams.CHI.questionable[1]",
        id="questionable-repeat",
    ),
    pytest.param(lambda d: _chi(d)["scenarios"].pop(), "teams.CHI.scenarios", id="scenario-count-short"),
    pytest.param(
        lambda d: _chi(d)["scenarios"].append(_chi(d)["scenarios"][1]),
        "teams.CHI.scenarios",
        id="scenario-count-long",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "if", {"Norman Powell": False}),
        "teams.CHI.scenarios[0].if",
        id="scenario-0-not-all-play",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 1, "if", {"Coby White": False}),
        "teams.CHI.scenarios[1].if",
        id="if-wrong-names",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 1, "if", {"Norman Powell": "out"}),
        "teams.CHI.scenarios[1].if",
        id="if-not-bool",
    ),
    pytest.param(_two_questionable, "teams.CHI.scenarios[3].if", id="if-repeated-case"),
    pytest.param(_set("teams", "CHI", "happened", 2), "teams.CHI.happened", id="happened-out-of-range"),
    pytest.param(_set("teams", "CHI", "happened", True), "teams.CHI.happened", id="happened-bool"),
    pytest.param(
        _set("teams", "TOR", "happened", 0), "teams.TOR.happened", id="happened-without-questionable"
    ),
    # players
    pytest.param(
        _set("teams", "CHI", "scenarios", 1, "players", [{}] * 26),
        "teams.CHI.scenarios[1].players",
        id="players-cap",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 1, "players", 0, "lo", 27.0),
        "teams.CHI.scenarios[1].players[0].lo",
        id="lo-above-min",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 1, "players", 0, "hi", 25.0),
        "teams.CHI.scenarios[1].players[0].hi",
        id="hi-below-min",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "players", 1, "hi", 60.5),
        "teams.CHI.scenarios[0].players[1].hi",
        id="hi-over-60",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "players", 0, "min", -1),
        "teams.CHI.scenarios[0].players[0].min",
        id="min-negative",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "players", 0, "min", float("nan")),
        "teams.CHI.scenarios[0].players[0].min",
        id="min-nan",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "players", 0, "l5", 61),
        "teams.CHI.scenarios[0].players[0].l5",
        id="l5-over-60",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "players", 0, "actual", 70.5),
        "teams.CHI.scenarios[0].players[0].actual",
        id="actual-over-70",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "players", 0, "start", "yes"),
        "teams.CHI.scenarios[0].players[0].start",
        id="start-not-bool",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "players", 0, "name", "x" * 81),
        "teams.CHI.scenarios[0].players[0].name",
        id="name-too-long",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "players", 0, "why", "x" * 601),
        "teams.CHI.scenarios[0].players[0].why",
        id="why-too-long",
    ),
    pytest.param(
        _set("teams", "CHI", "scenarios", 0, "players", 0, "line", 18.5),
        "teams.CHI.scenarios[0].players[0]",
        id="player-unknown-key",
    ),
    # flags
    pytest.param(_set("flags", [minutes_slate()["flags"][0]] * 121), "flags", id="flags-cap"),
    pytest.param(_set("flags", 0, "team", "tor"), "flags[0].team", id="flag-tricode"),
    pytest.param(_set("flags", 0, "gap", "-12"), "flags[0].gap", id="flag-number"),
    pytest.param(_set("flags", 0, "gap", 10**400), "flags[0].gap", id="flag-number-huge-int"),
    pytest.param(_set("flags", 0, "gap", 1001.0), "flags[0].gap", id="flag-number-too-large"),
    pytest.param(_set("flags", 0, "changed", None), "flags[0].changed", id="flag-changed-bool"),
    # swings
    pytest.param(_set("swings", [minutes_slate()["swings"][0]] * 61), "swings", id="swings-cap"),
    pytest.param(_set("swings", 0, "out", "Buddy Hield"), "swings[0].out", id="swing-out-not-questionable"),
    pytest.param(_set("swings", 0, "team", "TOR"), "swings[0].out", id="swing-out-other-team"),
    pytest.param(_set("swings", 0, "gainers", 0, "to", None), "swings[0].gainers[0].to", id="gainer-number"),
    # score
    pytest.param(_set("score", "flag_hits", 35), "score.flag_hits", id="flag-hits-over-flags"),
    # out (crf04/statsplus#545)
    pytest.param(_set("teams", "CHI", "out", {}), "teams.CHI.out", id="out-not-list"),
    pytest.param(
        lambda d: _chi(d).__setitem__("out", [dict(_chi(d)["out"][0], name=f"P{i}") for i in range(26)]),
        "teams.CHI.out",
        id="out-too-many",
    ),
    pytest.param(lambda d: _chi(d)["out"][0].update(extra=1), "teams.CHI.out[0]", id="out-unknown-key"),
    pytest.param(lambda d: _chi(d)["out"][0].pop("l5"), "teams.CHI.out[0].l5", id="out-missing-key"),
    pytest.param(
        lambda d: _chi(d)["out"][1].update(name="Zach Collins"), "teams.CHI.out[1].name", id="out-repeat-name"
    ),
    pytest.param(lambda d: _chi(d)["out"][0].update(name=""), "teams.CHI.out[0].name", id="out-empty-name"),
    pytest.param(
        lambda d: _chi(d)["out"][0].update(reason="r" * 121), "teams.CHI.out[0].reason", id="out-long-reason"
    ),
    pytest.param(
        lambda d: _chi(d)["out"][0].update(reason=None), "teams.CHI.out[0].reason", id="out-null-reason"
    ),
    pytest.param(
        lambda d: _chi(d)["out"][0].update(missed=-1), "teams.CHI.out[0].missed", id="out-missed-negative"
    ),
    pytest.param(
        lambda d: _chi(d)["out"][0].update(missed=1.0), "teams.CHI.out[0].missed", id="out-missed-float"
    ),
    pytest.param(
        lambda d: _chi(d)["out"][0].update(missed=True), "teams.CHI.out[0].missed", id="out-missed-bool"
    ),
    pytest.param(lambda d: _chi(d)["out"][0].update(l5=60.5), "teams.CHI.out[0].l5", id="out-l5-over-60"),
    pytest.param(lambda d: _chi(d)["out"][0].update(l5="14"), "teams.CHI.out[0].l5", id="out-l5-not-number"),
    pytest.param(
        lambda d: _chi(d)["out"][1].update(l5=10.0), "teams.CHI.out[1].l5", id="out-l5-without-missed"
    ),
    pytest.param(
        lambda d: _chi(d)["out"][0].update(missed=7), "teams.CHI.out[0].l5", id="out-l5-after-six-missed"
    ),
    pytest.param(
        lambda d: _chi(d)["out"][0].update(name="x" * 81), "teams.CHI.out[0].name", id="out-long-name"
    ),
    pytest.param(_out_overlap("questionable"), "teams.CHI.out[0].name", id="out-questionable"),
    pytest.param(_out_overlap("first-scenario"), "teams.CHI.out[0].name", id="out-read-in-scenario-0"),
    pytest.param(_out_overlap("last-scenario"), "teams.CHI.out[0].name", id="out-read-in-scenario-1"),
    pytest.param(
        lambda d: _chi(d)["out"][0].update(reason="G League - Two-Way"),
        "teams.CHI.out[0].reason",
        id="out-g-league",
    ),
    pytest.param(
        lambda d: _chi(d)["out"][0].update(missed=1_000_001), "teams.CHI.out[0].missed", id="out-missed-huge"
    ),
    pytest.param(lambda d: _chi(d)["out"][0].update(l5=-0.5), "teams.CHI.out[0].l5", id="out-l5-negative"),
    pytest.param(_set("score", "players", -1), "score.players", id="players-negative"),
    pytest.param(_set("score", "players", 2.5), "score.players", id="players-not-integer"),
    pytest.param(_set("score", "players", 10**400), "score.players", id="players-huge"),
    pytest.param(_set("score", "read", "4.0"), "score.read", id="read-not-number"),
]


@pytest.mark.parametrize(("mutate", "path"), REFUSALS)
def test_a_broken_rule_is_refused_naming_its_path(mutate, path):
    document = minutes_slate()
    mutate(document)

    with pytest.raises(InvalidInputError) as refused:
        validate_minutes_slate(document)

    assert refused.value.public_details == {"path": path}


def test_an_unfinished_date_refuses_a_score_and_a_happened_index():
    with_score = minutes_slate(finished=False)
    with_score["score"] = {"players": 1, "read": 1.0, "l5": 1.0, "flags": 0, "flag_hits": 0}
    with_happened = minutes_slate(finished=False)
    with_happened["teams"]["CHI"]["happened"] = 0

    with pytest.raises(InvalidInputError) as score_refused:
        validate_minutes_slate(with_score)
    with pytest.raises(InvalidInputError) as happened_refused:
        validate_minutes_slate(with_happened)

    assert score_refused.value.public_details == {"path": "score"}
    assert happened_refused.value.public_details == {"path": "teams.CHI.happened"}


def test_a_non_object_body_is_refused():
    with pytest.raises(InvalidInputError) as refused:
        validate_minutes_slate(["not", "an", "object"])

    assert refused.value.public_details == {"path": "body"}


@pytest.mark.parametrize(
    "document",
    [
        pytest.param(minutes_slate(), id="finished"),
        pytest.param(minutes_slate(finished=False), id="unfinished"),
    ],
)
def test_a_valid_document_is_returned_unchanged(document):
    expected = minutes_slate(finished=document["finished"])

    assert validate_minutes_slate(document) == expected


def test_limits_hold_at_their_edges():
    document = minutes_slate()
    player = document["teams"]["CHI"]["scenarios"][0]["players"][0]
    player.update({"lo": 0, "min": 60, "hi": 60, "l5": 60, "actual": 70, "name": "x" * 80, "why": "y" * 600})
    document["teams"]["CHI"]["happened"] = 1
    document["games"].append({"away": "LAL", "home": "BOS", "tip_at": None})
    document["score"]["flag_hits"] = document["score"]["flags"]
    out = document["teams"]["CHI"]["out"]
    out[0].update({"name": "o" * 80, "reason": "r" * 120, "missed": 6, "l5": 60})
    out[1].update({"missed": 7, "l5": None})
    out.extend({"name": f"P{i}", "reason": "", "missed": 0, "l5": 0} for i in range(23))

    assert len(out) == 25
    assert validate_minutes_slate(document) is document


def test_a_team_without_out_and_an_empty_out_are_both_valid():
    document = minutes_slate()
    document["teams"]["CHI"]["out"] = []

    assert "out" not in document["teams"]["TOR"]
    assert validate_minutes_slate(document) is document


def test_a_player_read_at_zero_minutes_may_be_out():
    document = minutes_slate()
    chi = document["teams"]["CHI"]
    chi["scenarios"][1]["players"].append(
        {**chi["scenarios"][1]["players"][0], "name": "Dalen Terry", "min": 0, "lo": 0}
    )
    chi["out"][0]["name"] = "Dalen Terry"

    assert validate_minutes_slate(document) is document
