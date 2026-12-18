"""Stored NBA.com player-tracking values per player-game (crf04/statsplus#349, #564).

Rebound chances, potential assists and the other values of the two tracking
feeds (touches, passes, secondary and free-throw assists, assist points
created, contested and rim-defended shots, distance and speed) arrive
separately from the box score and can lag it by hours, so they live apart from
the game ledger and are joined onto game-log rows at read time.  Every value is nullable: ``NULL`` means not
collected or absent from its feed, never zero.
"""

from sqlalchemy import Column, Date, DateTime, Float, Index, Integer, String

from . import Base


class PlayerGameTracking(Base):
    """One player's tracked values in one game."""

    __tablename__ = "player_game_tracking"

    game_id = Column(String(10), primary_key=True)
    player_id = Column(Integer, primary_key=True)
    season = Column(String(7), nullable=False)
    game_date = Column(Date, nullable=False)
    reb_chances = Column(Integer, nullable=True)
    oreb_chances = Column(Integer, nullable=True)
    dreb_chances = Column(Integer, nullable=True)
    potential_ast = Column(Integer, nullable=True)
    # Migration 092 (crf04/statsplus#564).
    touches = Column(Integer, nullable=True)
    passes_made = Column(Integer, nullable=True)
    passes_received = Column(Integer, nullable=True)
    secondary_ast = Column(Integer, nullable=True)
    ft_ast = Column(Integer, nullable=True)
    ast_pts_created = Column(Integer, nullable=True)
    contested_fgm = Column(Integer, nullable=True)
    contested_fga = Column(Integer, nullable=True)
    uncontested_fgm = Column(Integer, nullable=True)
    uncontested_fga = Column(Integer, nullable=True)
    rim_dfgm = Column(Integer, nullable=True)
    rim_dfga = Column(Integer, nullable=True)
    dist_miles = Column(Float, nullable=True)
    avg_speed = Column(Float, nullable=True)
    fetched_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_player_game_tracking_season_player", "season", "player_id"),
        Index("ix_player_game_tracking_season_game", "season", "game_id"),
    )


class PlayerTrackingAttempt(Base):
    """The last unsuccessful collection attempt for a game with no stored tracking,
    or the last refill that left a stored game without the statsplus#564 fields.

    Orders retries least-recently-tried first, so games whose tracking never
    publishes cannot starve newer ones under a bounded run.
    """

    __tablename__ = "player_tracking_attempts"

    game_id = Column(String(10), primary_key=True)
    season = Column(String(7), nullable=False)
    outcome = Column(String(16), nullable=False)
    last_attempt_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_player_tracking_attempts_season", "season"),)
