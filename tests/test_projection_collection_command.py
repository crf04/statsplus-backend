"""Operator entry-point contracts for scheduled projection collection."""

from __future__ import annotations

import os
import subprocess
import sys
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

    monkeypatch.setattr(projection_collection_service.time, "sleep", sleep)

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

    monkeypatch.setattr(projection_collection_service.time, "sleep", sleep)

    assert projection_collection_service.run(command) == 2

    assert len(log.read_text().split()) == 2
    assert sleeps == [300]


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
