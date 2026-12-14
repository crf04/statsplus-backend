"""One Minutes Slate document per Slate Date (crf04/statsplus#534).

The owner's local prop-research pipeline pushes each date's document through
``PUT /api/admin/minutes/slates/<date>``; signed-in users read it back
unchanged.  ``document`` holds the validated JSON exactly as pushed.
"""

from sqlalchemy import Column, Date, DateTime, Text

from . import Base


class MinutesSlate(Base):
    """The stored Minutes Slate document for one US Eastern Slate Date."""

    __tablename__ = "minutes_slates"

    slate_date = Column(Date, primary_key=True)
    #: The pushed document as JSON text.
    document = Column(Text, nullable=False)
    #: When the stored document last changed; an identical re-push leaves it.
    updated_at = Column(DateTime(timezone=True), nullable=False)
