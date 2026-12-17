"""A user's watched players, their last changes check and each answer's window (crf04/statsplus#558)."""

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text

from . import Base


class WatchedPlayer(Base):
    """One player on one user's watchlist."""

    __tablename__ = "user_watchlist"

    firebase_uid = Column(String(128), ForeignKey("users.firebase_uid", ondelete="CASCADE"), primary_key=True)
    player_id = Column(Integer, primary_key=True)
    #: The catalog name when he was added, kept for a player who later leaves the catalog.
    name = Column(String(255), nullable=False)
    added_at = Column(DateTime(timezone=True), nullable=False)


class ChangesCheck(Base):
    """The user's previous ``POST /api/user/changes`` call: where the next one starts."""

    __tablename__ = "user_change_checks"

    firebase_uid = Column(String(128), ForeignKey("users.firebase_uid", ondelete="CASCADE"), primary_key=True)
    checked_at = Column(DateTime(timezone=True), nullable=False)
    #: The newest ``nba_official`` injury source stored at that call, the next call's baseline.
    injury_source_id = Column(Integer, nullable=True)
    #: JSON list of the pulled line cells that call saw, so a pull is reported once.
    pulled_lines = Column(Text, nullable=False)
    #: The newest sportsbook quote row (``quote_id``) that call read; the next call's lines start there.
    quote_id = Column(Integer, nullable=True)


class ChangesWindow(Base):
    """One changes answer's window, which ``from_check`` re-reads without recording a check."""

    __tablename__ = "user_change_windows"

    #: The answer's opaque ``check`` token.
    token = Column(String(32), primary_key=True)
    firebase_uid = Column(
        String(128), ForeignKey("users.firebase_uid", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at = Column(DateTime(timezone=True), nullable=False)
    #: JSON: the date, since and its origin, checked_at, the baseline and newest injury
    #: sources, the first and last quote rows read, the pulled lines counted as seen at
    #: the start and those pulled at the end.
    window = Column(Text, nullable=False)
