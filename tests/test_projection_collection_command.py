"""Operator entry-point contracts for scheduled projection collection."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config.settings import ProjectionCollectionSettings
from scripts import collect_projections, projection_collection_service

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def test_railway_service_script_imports_when_executed_by_file_path(tmp_path):
    script = REPOSITORY_ROOT / "scripts" / "projection_collection_service.py"
    scripts_directory = script.parent
    command = (
        "import runpy, sys; "
        f"root={str(REPOSITORY_ROOT)!r}; "
        f"sys.path=[{str(scripts_directory)!r}] + [p for p in sys.path if p != root]; "
        f"runpy.run_path({str(script)!r}, run_name='projection_collection_service_entry')"
    )

    completed = subprocess.run(
        [sys.executable, "-c", command],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )

    assert completed.returncode == 0, completed.stderr


def _settings(**collection):
    return SimpleNamespace(
        nba=SimpleNamespace(current_season="2025-26"),
        projection_collection=ProjectionCollectionSettings(**collection),
    )


def _coordinator(result, runs):
    def run():
        runs.append("run")
        return result

    return SimpleNamespace(run=run)


def test_one_shot_cli_and_service_beat_share_one_coordinator_path(monkeypatch, capsys):
    dependency_builds = []
    coordinator_runs = []
    settings = _settings()
    monkeypatch.setattr(collect_projections, "load_settings", lambda **_kwargs: settings)

    def build_dependencies(candidate_settings):
        dependency_builds.append(candidate_settings)
        return SimpleNamespace(
            projection_collection_coordinator=_coordinator(
                SimpleNamespace(status="complete", reason="collected"), coordinator_runs
            )
        )

    monkeypatch.setattr(collect_projections, "build_dependencies", build_dependencies)
    monkeypatch.setenv("DATABASE_URL", "postgresql://collector.example/statsplus")

    assert collect_projections.main(["--database-url", "postgresql://collector.example/statsplus"]) == 0
    assert projection_collection_service.run_beat() == 0

    assert capsys.readouterr().out == "complete: collected\ncomplete: collected\n"
    assert dependency_builds == [settings, settings]
    assert coordinator_runs == ["run", "run"]


def test_a_beat_exits_nonzero_when_every_provider_collection_fails(monkeypatch):
    coordinator_runs = []
    monkeypatch.setattr(collect_projections, "load_settings", lambda **_kwargs: _settings())
    monkeypatch.setattr(
        collect_projections,
        "build_dependencies",
        lambda _settings: SimpleNamespace(
            projection_collection_coordinator=_coordinator(
                SimpleNamespace(status="partial", reason="provider_collection_failed"), coordinator_runs
            )
        ),
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql://collector.example/statsplus")

    assert projection_collection_service.run_beat() == 1
    assert coordinator_runs == ["run"]


@pytest.mark.parametrize(
    ("database_url", "collection"),
    [
        ("", {}),
        ("sqlite:///nba_play_types.db", {}),
        ("postgresql://collector.example/statsplus", {"slow_interval": timedelta(minutes=10)}),
    ],
    ids=["no-database", "demo-database", "lapsing-cadence"],
)
def test_a_beat_refuses_its_configuration_before_any_provider_work(monkeypatch, database_url, collection):
    monkeypatch.setattr(collect_projections, "load_settings", lambda **_kwargs: _settings(**collection))
    monkeypatch.setattr(
        collect_projections,
        "build_dependencies",
        lambda _settings: (_ for _ in ()).throw(AssertionError("a refused beat must not build providers")),
    )
    monkeypatch.setenv("DATABASE_URL", database_url)

    assert projection_collection_service.run_beat() == 2


def _patch_sleep(monkeypatch, sleep):
    """Replace the service's sleep only; subprocess's own timed wait keeps the real one."""

    monkeypatch.setattr(
        projection_collection_service,
        "time",
        SimpleNamespace(sleep=sleep, monotonic=time.monotonic),
    )


def _beat_script(tmp_path, exit_codes):
    """A stand-in beat that records its process id and exits with the next code."""

    log = tmp_path / "beats.log"
    script = tmp_path / "beat.py"
    script.write_text(
        "import os, sys\n"
        f"log = {str(log)!r}\n"
        "count = len(open(log).read().split()) if os.path.exists(log) else 0\n"
        "open(log, 'a').write(f'{os.getpid()}\\n')\n"
        f"sys.exit({list(exit_codes)!r}[count])\n"
    )
    return [sys.executable, str(script)], log


def test_the_service_runs_every_beat_in_its_own_process_and_keeps_going_after_a_failure(
    monkeypatch, tmp_path, capsys
):
    command, log = _beat_script(tmp_path, [0, 1, 0])
    sleeps = []

    class ThreeBeatsComplete(Exception):
        pass

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 3:
            raise ThreeBeatsComplete

    _patch_sleep(monkeypatch, sleep)

    with pytest.raises(ThreeBeatsComplete):
        projection_collection_service.run(command)

    beat_pids = log.read_text().split()
    assert len(beat_pids) == 3
    assert len(set(beat_pids)) == 3
    assert str(os.getpid()) not in beat_pids
    assert sleeps == [300, 300, 300]
    assert capsys.readouterr().out == "projection collector beat failed with exit code 1\n"


def test_the_service_stops_when_a_beat_refuses_its_configuration(monkeypatch, tmp_path):
    command, log = _beat_script(tmp_path, [0, 2, 0])
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > 2:
            raise AssertionError("the service kept looping after a refused configuration")

    _patch_sleep(monkeypatch, sleep)

    assert projection_collection_service.run(command) == 2

    assert len(log.read_text().split()) == 2
    assert sleeps == [300]


def test_the_service_kills_a_beat_that_hangs_and_carries_on(monkeypatch, tmp_path, capsys):
    log = tmp_path / "beats.log"
    script = tmp_path / "beat.py"
    script.write_text(
        "import os, sys, time\n"
        f"log = {str(log)!r}\n"
        "count = len(open(log).read().split()) if os.path.exists(log) else 0\n"
        "open(log, 'a').write(f'{os.getpid()}\\n')\n"
        "if count == 0:\n"
        "    time.sleep(60)\n"
    )
    sleeps = []

    class TwoBeatsComplete(Exception):
        pass

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise TwoBeatsComplete

    _patch_sleep(monkeypatch, sleep)
    started = time.monotonic()

    with pytest.raises(TwoBeatsComplete):
        projection_collection_service.run([sys.executable, str(script)], timeout_seconds=1)

    assert time.monotonic() - started < 30
    hung_pid, next_pid = (int(pid) for pid in log.read_text().split())
    with pytest.raises(ProcessLookupError):
        os.kill(hung_pid, 0)
    assert next_pid != hung_pid
    assert 298 <= sleeps[0] < 300
    assert sleeps[1] == 300
    assert capsys.readouterr().out == "projection collector beat killed after 1 s\n"


def _run_beat_entry(coordinator_run: str, prelude: str = "") -> subprocess.CompletedProcess[str]:
    """Run ``projection_collection_service.py --beat`` as ``__main__`` with a stand-in coordinator."""

    script = REPOSITORY_ROOT / "scripts" / "projection_collection_service.py"
    program = textwrap.dedent(
        f"""
        import runpy, sys, threading
        from types import SimpleNamespace
        sys.path.insert(0, {str(REPOSITORY_ROOT)!r})
        from app.config.settings import ProjectionCollectionSettings
        from scripts import collect_projections
        {textwrap.indent(textwrap.dedent(prelude), " " * 8).lstrip()}
        settings = SimpleNamespace(
            nba=SimpleNamespace(current_season="2025-26"),
            projection_collection=ProjectionCollectionSettings(),
        )

        class Coordinator:
            def run(self):
        {textwrap.indent(textwrap.dedent(coordinator_run), " " * 16)}

        collect_projections.load_settings = lambda **_kwargs: settings
        collect_projections.build_dependencies = lambda _settings: SimpleNamespace(
            projection_collection_coordinator=Coordinator()
        )
        sys.argv = [{str(script)!r}, "--beat"]
        runpy.run_path({str(script)!r}, run_name="__main__")
        print("the beat entry returned instead of exiting")
        """
    )
    environment = {key: value for key, value in os.environ.items() if key != "SENTRY_DSN"}
    environment["DATABASE_URL"] = "postgresql://collector.example/statsplus"
    return subprocess.run(
        [sys.executable, "-c", program],
        cwd=REPOSITORY_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_the_beat_entry_runs_exactly_one_beat_and_exits_zero():
    completed = _run_beat_entry(
        """
        return SimpleNamespace(status="complete", reason="collected")
        """
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "complete: collected\n"


def test_a_beat_exits_with_its_code_while_a_provider_worker_thread_is_still_blocked():
    started = time.monotonic()

    completed = _run_beat_entry(
        """
        threading.Thread(target=threading.Event().wait, name="stuck-provider").start()
        return SimpleNamespace(status="partial", reason="provider_collection_failed")
        """
    )

    assert time.monotonic() - started < 30
    assert completed.returncode == 1, completed.stderr
    assert completed.stdout == "partial: provider_collection_failed\n"


def test_a_beat_that_raises_exits_one_with_its_traceback():
    completed = _run_beat_entry(
        """
        raise ValueError("board exploded")
        """
    )

    assert completed.returncode == 1
    assert completed.stdout == ""
    assert "ValueError: board exploded" in completed.stderr


def test_a_beat_that_finds_the_lease_busy_exits_distinctly_and_the_cli_does_not(monkeypatch, capsys):
    busy = SimpleNamespace(status="busy", reason="lease_held")
    monkeypatch.setattr(collect_projections, "load_settings", lambda **_kwargs: _settings())
    monkeypatch.setattr(
        collect_projections,
        "build_dependencies",
        lambda _settings: SimpleNamespace(projection_collection_coordinator=_coordinator(busy, [])),
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql://collector.example/statsplus")

    assert projection_collection_service.run_beat() == 3
    assert collect_projections.main(["--database-url", "postgresql://collector.example/statsplus"]) == 0
    assert capsys.readouterr().out == "busy: lease_held\nbusy: lease_held\n"


_LATE_RENEWAL_BEAT = """
import os, sys, time
clock, log = CLOCK, LOG
now = float(open(clock).read())
beats = open(log).read().splitlines() if os.path.exists(log) else []

def finish(seconds, line, code):
    open(log, "a").write(line + "\\n")
    open(clock, "w").write(str(now + seconds))
    sys.exit(code)

if not beats:
    # The beat the service kills at its timeout; it renewed the lease at
    # about 230 s, so the lease stays held until 410 s after it started.
    open(log, "a").write(f"hung {now}\\n")
    open(clock, "w").write(str(now + 240))
    time.sleep(60)
lease_expires = float(beats[0].split()[1]) + 410
if now < lease_expires:
    finish(10, f"busy {now}", 3)
finish(60, f"collected {now}", 0)
"""


def _virtual_clock(monkeypatch, clock, log, stop_after):
    """Drive the service on a clock the stand-in beats also advance."""

    sleeps = []

    class Stop(Exception):
        pass

    def sleep(seconds):
        sleeps.append(seconds)
        clock.write_text(str(float(clock.read_text()) + seconds))
        if stop_after(log.read_text().splitlines(), sleeps):
            raise Stop

    _patch_sleep(monkeypatch, sleep)
    monkeypatch.setattr(projection_collection_service.time, "monotonic", lambda: float(clock.read_text()))
    return sleeps, Stop


def test_a_beat_killed_while_it_holds_a_renewed_lease_is_followed_by_a_poll_inside_the_live_window(
    monkeypatch, tmp_path
):
    from app.services.projection_archive import PROJECTION_LIVE_MAX_AGE

    # The previous beat confirmed every provider at 0 s; the service woke at 300 s.
    clock = tmp_path / "clock"
    clock.write_text("300")
    log = tmp_path / "beats.log"
    script = tmp_path / "beat.py"
    script.write_text(_LATE_RENEWAL_BEAT.replace("CLOCK", repr(str(clock))).replace("LOG", repr(str(log))))
    sleeps, Stop = _virtual_clock(
        monkeypatch,
        clock,
        log,
        lambda beats, sleeps: beats[-1].startswith("collected") or len(sleeps) > 20,
    )

    with pytest.raises(Stop):
        projection_collection_service.run([sys.executable, str(script)], timeout_seconds=1)

    beats = log.read_text().splitlines()
    assert beats[0] == "hung 300.0"
    assert beats[-1].startswith("collected")
    collected_at = float(beats[-1].split()[1])
    # The collecting beat writes its confirmation within its 60 s.
    assert collected_at + 60 < PROJECTION_LIVE_MAX_AGE.total_seconds()
    assert set(beats[1:-1]) <= {line for line in beats if line.startswith("busy")}


def test_busy_retries_are_bounded_and_fall_back_to_the_beat(monkeypatch, tmp_path, capsys):
    command, log = _beat_script(tmp_path, [3] * 20)
    sleeps = []

    class Stop(Exception):
        pass

    def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 10:
            raise Stop

    _patch_sleep(monkeypatch, sleep)

    with pytest.raises(Stop):
        projection_collection_service.run(command)

    assert sleeps == [30] * 8 + [300, 30]
    assert len(log.read_text().split()) == 10
    # A busy lease is not a failed beat.
    assert capsys.readouterr().out == ""


def test_a_beat_leaves_queued_refresh_jobs_unclaimed(tmp_path):
    from datetime import UTC, datetime

    from sqlalchemy import create_engine, insert, select

    from app.migrations import run_migrations
    from app.models.job import DataRefreshJob

    database_url = f"sqlite:///{tmp_path / 'collector.sqlite3'}"
    engine = create_engine(database_url)
    run_migrations(engine)
    with engine.begin() as connection:
        connection.execute(
            insert(DataRefreshJob.__table__).values(
                job_id="00000000-0000-0000-0000-000000000001",
                operation="update_database",
                status="queued",
                progress=0.0,
                created_at=datetime.now(UTC),
                attempt_count=0,
            )
        )
    script = REPOSITORY_ROOT / "scripts" / "projection_collection_service.py"
    # A deployed (non-testing) environment, where the dispatcher would start.
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "DATABASE_URL": database_url,
        "FLASK_ENV": "development",
        "DFS_ENABLED_PROVIDERS": "",
    }

    completed = subprocess.run(
        [sys.executable, str(script), "--beat"],
        cwd=REPOSITORY_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    with engine.connect() as connection:
        job = connection.execute(select(DataRefreshJob.__table__)).mappings().one()
    assert (job["status"], job["attempt_count"], job["lease_owner"]) == ("queued", 0, None)


_BUFFERED_SENTRY = """
import json, queue, time as _time
from sentry_sdk.transport import Transport
from app.utils import sentry_setup

class Buffered(Transport):
    # Delivers on a background thread, as the HTTP transport does, so only an
    # explicit flush gets an event out before os._exit.
    def __init__(self, options=None):
        super().__init__(options)
        self._queue = queue.Queue()
        threading.Thread(target=self._deliver, daemon=True).start()

    def _deliver(self):
        while True:
            envelope = self._queue.get()
            _time.sleep(0.5)
            event = envelope.get_event()
            if event:
                values = event.get("exception", {}).get("values", [])
                with open(DELIVERED, "a") as delivered:
                    delivered.write(json.dumps([(v["type"], v["value"]) for v in values]) + "\\n")
            self._queue.task_done()

    def capture_envelope(self, envelope):
        self._queue.put(envelope)

    def flush(self, timeout, callback=None):
        self._queue.join()

real_init = sentry_setup.init_sentry
sentry_setup.init_sentry = lambda: real_init(
    {"SENTRY_DSN": "https://public@o0.ingest.sentry.io/1"}, transport=Buffered()
)
"""


def test_a_beat_that_raises_delivers_its_sentry_event_before_exiting(tmp_path):
    delivered = tmp_path / "delivered.jsonl"

    completed = _run_beat_entry(
        """
        raise ValueError("board exploded")
        """,
        prelude=_BUFFERED_SENTRY.replace("DELIVERED", repr(str(delivered))),
    )

    assert completed.returncode == 1, completed.stderr
    assert delivered.read_text() == '[["ValueError", "board exploded"]]\n'


def test_the_railway_service_refuses_a_missing_database_and_exits_without_looping(tmp_path):
    script = REPOSITORY_ROOT / "scripts" / "projection_collection_service.py"
    environment = {key: value for key, value in os.environ.items() if key != "DATABASE_URL"}

    completed = subprocess.run(
        [sys.executable, str(script)],
        cwd=REPOSITORY_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert completed.returncode == 2, completed.stderr
    assert "DATABASE_URL is required" in completed.stdout


def test_the_long_running_service_process_never_imports_the_application():
    script = REPOSITORY_ROOT / "scripts" / "projection_collection_service.py"
    command = (
        "import runpy, sys; "
        f"runpy.run_path({str(script)!r}, run_name='projection_collection_service_entry'); "
        "print(sorted(m for m in sys.modules if m == 'app' or m.startswith(('app.', 'scripts.'))))"
    )

    completed = subprocess.run(
        [sys.executable, "-c", command],
        cwd=REPOSITORY_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    assert completed.stdout == "[]\n"


def test_cli_rejects_a_non_current_season_before_dependency_or_provider_work(
    monkeypatch,
):
    settings = SimpleNamespace(nba=SimpleNamespace(current_season="2025-26"))
    monkeypatch.setattr(collect_projections, "load_settings", lambda **_kwargs: settings)
    monkeypatch.setattr(
        collect_projections,
        "build_dependencies",
        lambda _settings: (_ for _ in ()).throw(
            AssertionError("dependencies must not be built for an invalid season")
        ),
    )

    with pytest.raises(SystemExit) as error:
        collect_projections.main(
            [
                "--database-url",
                "postgresql://collector.example/statsplus",
                "--season",
                "2024-25",
            ]
        )

    assert error.value.code == 2


def test_one_shot_cli_exits_nonzero_when_every_provider_collection_fails(
    monkeypatch,
):
    coordinator = SimpleNamespace(
        run=lambda: SimpleNamespace(
            status="partial",
            reason="provider_collection_failed",
        )
    )
    settings = SimpleNamespace(nba=SimpleNamespace(current_season="2025-26"))
    monkeypatch.setattr(collect_projections, "load_settings", lambda **_kwargs: settings)
    monkeypatch.setattr(
        collect_projections,
        "build_dependencies",
        lambda _settings: SimpleNamespace(projection_collection_coordinator=coordinator),
    )

    exit_code = collect_projections.main(["--database-url", "postgresql://collector.example/statsplus"])

    assert exit_code == 1
