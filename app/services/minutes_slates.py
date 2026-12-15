"""Store and serve pushed Minutes Slates (crf04/statsplus#534).

The owner's pipeline pushes one validated document per Slate Date; a push
replaces that date's document, and pushing the same document again leaves the
row, ``updated_at`` included, as it was.  Reads return the stored JSON text
unchanged.  The index derives only the per-date counts and the ``record``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine

from app.domain.minutes_slate import validate_minutes_slate
from app.errors import InvalidInputError, ResourceNotFoundError
from app.models.minutes_slate import MinutesSlate


class MinutesSlateNotFoundError(ResourceNotFoundError):
    """No Minutes Slate is stored for the date; the contract names this ``not_found``."""

    code = "not_found"


class MinutesSlateService:
    def __init__(self, engine: Engine, *, clock: Callable[[], datetime] | None = None) -> None:
        self._engine = engine
        self._clock = clock or (lambda: datetime.now(UTC))

    def store(self, slate_date: date, document: Any) -> None:
        """Validate ``document`` and upsert it as ``slate_date``'s Minutes Slate."""
        validate_minutes_slate(document)
        if document["date"] != slate_date.isoformat():
            raise InvalidInputError("date must equal the path date.", public_details={"path": "date"})
        text = json.dumps(document, ensure_ascii=False, separators=(",", ":"))
        table = MinutesSlate.__table__
        with self._engine.begin() as connection:
            dialect_insert = postgresql_insert if connection.dialect.name == "postgresql" else sqlite_insert
            statement = dialect_insert(table).values(
                slate_date=slate_date, document=text, updated_at=self._clock()
            )
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=[table.c.slate_date],
                    set_={
                        "document": statement.excluded.document,
                        "updated_at": statement.excluded.updated_at,
                    },
                    where=table.c.document != statement.excluded.document,
                )
            )

    def read(self, slate_date: date) -> str:
        """The stored document's JSON text, exactly as pushed."""
        table = MinutesSlate.__table__
        with self._engine.connect() as connection:
            text = connection.execute(
                select(table.c.document).where(table.c.slate_date == slate_date)
            ).scalar_one_or_none()
        if text is None:
            raise MinutesSlateNotFoundError("No Minutes Slate is stored for that date.")
        return text

    def index(self) -> dict[str, Any]:
        """Every stored date, newest first, and the record over finished dates."""
        table = MinutesSlate.__table__
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(table.c.slate_date, table.c.document).order_by(table.c.slate_date.desc())
            ).all()
        dates = []
        for slate_date, text in rows:
            document = json.loads(text)
            dates.append(
                {
                    "date": slate_date.isoformat(),
                    "games": len(document["games"]),
                    "flags": len(document["flags"]),
                    "score": document["score"],
                }
            )
        return {"dates": dates, "record": _record([entry["score"] for entry in dates])}


def _record(scores: list[dict[str, Any] | None]) -> dict[str, Any]:
    scored = [score for score in scores if score is not None]
    return {
        "players": sum(score["players"] for score in scored),
        "read": _weighted_mean(scored, "read"),
        "l5": _weighted_mean(scored, "l5"),
        "flags": sum(score["flags"] for score in scored),
        "flag_hits": sum(score["flag_hits"] for score in scored),
    }


def _weighted_mean(scores: list[dict[str, Any]], key: str) -> float | None:
    """The ``players``-weighted mean of ``key`` over dates that carry it, to two decimals."""
    carried = [score for score in scores if score[key] is not None]
    weight = sum(score["players"] for score in carried)
    if weight == 0:
        return None
    return round(sum(score[key] * score["players"] for score in carried) / weight, 2)
