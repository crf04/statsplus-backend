"""A valid Minutes Slate document (crf04/statsplus#534) for tests to mutate."""

from __future__ import annotations


def _player(name, minutes, **overrides):
    player = {
        "name": name,
        "start": False,
        "min": minutes,
        "lo": minutes - 6.0,
        "hi": minutes + 6.0,
        "changed": False,
        "l5": 21.3,
        "why": "bench wing; 21.3 last five",
    }
    player.update(overrides)
    return player


def minutes_slate(date="2026-12-10", *, finished=True, score=None):
    """A finished two-game date whose CHI case splits on Norman Powell; CHI has two out, TOR no `out`."""
    return {
        "date": date,
        "updated_at": "2026-12-10T11:42:00-05:00",
        "finished": finished,
        "games": [
            {"away": "NYK", "home": "CHA", "tip_at": "2026-12-10T19:00:00-05:00"},
            {"away": "CHI", "home": "TOR", "tip_at": "2026-12-10T19:30:00-05:00"},
        ],
        "teams": {
            "CHI": {
                "questionable": ["Norman Powell"],
                "happened": 0 if finished else None,
                "scenarios": [
                    {
                        "if": {"Norman Powell": True},
                        "players": [
                            _player("Buddy Hield", 20.0, **({"actual": 22.5} if finished else {})),
                            _player("Norman Powell", 30.0, start=True, l5=None),
                        ],
                    },
                    {
                        "if": {"Norman Powell": False},
                        "players": [_player("Buddy Hield", 26.0, changed=True)],
                    },
                ],
                "out": [
                    {"name": "Zach Collins", "reason": "Right Ankle Sprain", "missed": 0, "l5": 14.2},
                    {"name": "Lonzo Ball", "reason": "Left Knee Surgery", "missed": None, "l5": None},
                ],
            },
            "TOR": {
                "questionable": [],
                "happened": None,
                "scenarios": [{"if": {}, "players": [_player("Allen Graves", 16.0)]}],
            },
        },
        "flags": [
            {
                "team": "TOR",
                "name": "Allen Graves",
                "min": 16.0,
                "l5": 28.4,
                "gap": -12.4,
                "why": "returns to second unit",
                "changed": True,
                "actual": 16.0 if finished else None,
            }
        ],
        "swings": [
            {
                "team": "CHI",
                "out": "Norman Powell",
                "gainers": [{"name": "Buddy Hield", "from": 20.0, "to": 26.0}],
            }
        ],
        "score": (
            score
            if score is not None or not finished
            else {"players": 251, "read": 4.02, "l5": 4.27, "flags": 34, "flag_hits": 25}
        ),
    }
