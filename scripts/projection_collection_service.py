#!/usr/bin/env python3
"""Keep the dedicated Railway projection collector awake on a five-minute beat.

Each beat runs in a fresh child process (this script with ``--beat``) that
builds the application, collects once and exits, so the memory a beat
allocates goes back to the system instead of staying with a long-lived
allocator.  The waiting parent imports only the standard library.

A beat ends with ``os._exit`` after flushing its output and Sentry, so a
provider worker thread still blocked on the network cannot keep the child
alive after the board has returned.  The parent also kills a child that runs
past ``BEAT_TIMEOUT_SECONDS`` and carries on with the next beat.  A killed
beat can leave the collector lease held for up to a lease duration after its
last renewal, so a beat that finds the lease busy exits ``LEASE_BUSY`` and the
service retries every ``BUSY_RETRY_SECONDS`` instead of waiting a full beat.

A beat never starts the durable data-refresh dispatcher: it would claim queued
admin refresh jobs that the beat's forced exit then abandons mid-run.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
import traceback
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

#: Longest a beat child may run before the service kills it.  A healthy beat
#: is the child's start-up (10-30 s) plus the board deadline
#: (``PROJECTION_COLLECTION_BOARD_DEADLINE_SECONDS``, 45 s) and the mapping
#: and recording work the lease (``PROJECTION_COLLECTION_LEASE_SECONDS``,
#: 180 s) is sized to cover, so this sits a minute above start-up plus the
#: lease.  The parent cannot read those settings without importing the app,
#: so raise this constant with them.
BEAT_TIMEOUT_SECONDS = 240

#: A beat's exit code when another worker holds the collector lease (or this
#: beat lost it).
LEASE_BUSY = 3

#: How soon the service retries a beat that found the lease busy, and how many
#: times in a row.  Eight retries (four minutes) outlast the 180-second lease a
#: killed beat may have renewed just before it was killed; after that the
#: service falls back to the normal beat so a lease another healthy collector
#: holds does not start a child every 30 seconds for ever.
BUSY_RETRY_SECONDS = 30
MAX_BUSY_RETRIES = 8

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

    from app.services.job_service import DEFER_DISPATCHER_ENV
    from app.utils.sentry_setup import init_sentry
    from scripts import collect_projections

    # Construct the refresh-job service without recovering queued jobs or
    # polling: the beat's forced exit would kill any job it claimed.  Web
    # workers own refresh jobs.
    os.environ[DEFER_DISPATCHER_ENV] = "1"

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
    return collect_projections.run_once(
        dependencies.projection_collection_coordinator,
        busy_exit_code=LEASE_BUSY,
    )


def run(
    command: Sequence[str] = BEAT_COMMAND,
    timeout_seconds: float = BEAT_TIMEOUT_SECONDS,
) -> int:
    """Run a beat process every ``BEAT_SECONDS`` until one refuses its configuration."""

    busy_retries = 0
    while True:
        started = time.monotonic()
        try:
            code = subprocess.run(command, check=False, timeout=timeout_seconds).returncode
        except subprocess.TimeoutExpired:
            # subprocess.run has killed and reaped the child.  It may still
            # hold the collector lease, which expires on its own; wait only
            # the rest of this beat so a hung beat costs one beat, not two.
            print(
                f"projection collector beat killed after {timeout_seconds:g} s",
                flush=True,
            )
            busy_retries = 0
            time.sleep(max(0.0, BEAT_SECONDS - (time.monotonic() - started)))
            continue
        if code == CONFIGURATION_REFUSED:
            return code
        if code == LEASE_BUSY and busy_retries < MAX_BUSY_RETRIES:
            busy_retries += 1
            time.sleep(BUSY_RETRY_SECONDS)
            continue
        busy_retries = 0
        if code not in (0, LEASE_BUSY):
            print(f"projection collector beat failed with exit code {code}", flush=True)
        time.sleep(BEAT_SECONDS)


def _flush_and_exit(code: int) -> None:
    """Leave without joining worker threads that may still wait on a provider."""

    sentry_sdk = sys.modules.get("sentry_sdk")
    if sentry_sdk is not None and sentry_sdk.get_client().is_active():
        sentry_sdk.flush(timeout=5)
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


def beat_main() -> None:
    """Run one beat as this process and exit with its code."""

    try:
        code = run_beat()
    except Exception:
        traceback.print_exc()
        sentry_sdk = sys.modules.get("sentry_sdk")
        if sentry_sdk is not None and sentry_sdk.get_client().is_active():
            sentry_sdk.capture_exception()
        code = 1
    _flush_and_exit(code)


if __name__ == "__main__":
    if sys.argv[1:] == ["--beat"]:
        beat_main()
    raise SystemExit(run())
