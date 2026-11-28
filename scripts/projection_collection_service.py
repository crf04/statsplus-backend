#!/usr/bin/env python3
"""Keep the dedicated Railway projection collector awake on a five-minute beat.

Each beat runs in a fresh child process (this script with ``--beat``) that
builds the application, collects once and exits, so the memory a beat
allocates goes back to the system instead of staying with a long-lived
allocator.  The waiting parent imports only the standard library.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

#: How often the service wakes to ask whether a provider is due.
BEAT_SECONDS = 300

#: A beat's exit code when the service's configuration refuses to collect;
#: the service stops rather than retrying a configuration that cannot change.
CONFIGURATION_REFUSED = 2

BEAT_COMMAND = (sys.executable, str(Path(__file__).resolve()), "--beat")


def check_cadence(settings: object) -> None:
    """Refuse a cadence that lets Latest Player Projections lapse between polls.

    A provider is polled on the first beat at or after ``last_poll + interval``,
    so the gap between confirmations can reach the interval plus one beat.
    Latest projections are live only while that confirmation is younger than
    ``PROJECTION_LIVE_MAX_AGE``; a longer gap empties every Slate and Matchup
    pool until the next poll.
    """

    from app.services.projection_archive import PROJECTION_LIVE_MAX_AGE

    beat = timedelta(seconds=BEAT_SECONDS)
    for name in ("slow_interval", "fast_interval"):
        interval = getattr(settings, name)
        if interval + beat >= PROJECTION_LIVE_MAX_AGE:
            raise RuntimeError(
                f"projection collection {name} of {interval} plus the "
                f"{beat} beat reaches the {PROJECTION_LIVE_MAX_AGE} live window; "
                "lines would disappear between polls"
            )


def run_beat() -> int:
    """Run one beat in this process and return its exit code."""

    from app.utils.sentry_setup import init_sentry
    from scripts import collect_projections

    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        print("refused: DATABASE_URL is required for projection collection")
        return CONFIGURATION_REFUSED
    if collect_projections.is_demo_database_url(database_url):
        print("refused: the read-only demo database cannot collect projections")
        return CONFIGURATION_REFUSED
    # The coordinator logs a snapshot the archive refuses at ERROR; Sentry
    # reports it when SENTRY_DSN is set.
    init_sentry()
    settings = collect_projections.load_settings(overrides={"DATABASE_URL": database_url})
    try:
        check_cadence(settings.projection_collection)
    except RuntimeError as error:
        print(f"refused: {error}")
        return CONFIGURATION_REFUSED
    dependencies = collect_projections.build_dependencies(settings)
    return collect_projections.run_once(dependencies.projection_collection_coordinator)


def run(command: Sequence[str] = BEAT_COMMAND) -> int:
    """Run a beat process every ``BEAT_SECONDS`` until one refuses its configuration."""

    while True:
        code = subprocess.run(command, check=False).returncode
        if code == CONFIGURATION_REFUSED:
            return code
        if code != 0:
            print(f"projection collector beat failed with exit code {code}", flush=True)
        time.sleep(BEAT_SECONDS)


if __name__ == "__main__":
    raise SystemExit(run_beat() if sys.argv[1:] == ["--beat"] else run())
