"""Portable launcher tests; injected dispatch never starts a server."""

from pathlib import Path
import subprocess

import pytest

from scripts import run as launcher
from scripts.setup import venv_python


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "launch repository with spaces"
    root.mkdir()
    (root / "streamlit_app.py").write_text("# app placeholder\n")
    return root


def install_interpreter(root, platform="posix"):
    python = venv_python(root / ".venv", platform)
    python.parent.mkdir(parents=True)
    python.touch()
    return python


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_launch_uses_local_interpreter_and_preserves_arguments(repository, platform, monkeypatch):
    python = install_interpreter(repository, platform)
    monkeypatch.setenv("FUNDOPS_DB_PATH", "custom audit.db")
    calls = []

    def runner(arguments, **options):
        calls.append((arguments, options))
        return subprocess.CompletedProcess(arguments, 0)

    arguments = ["--server.port", "8502", "--", "literal value with spaces", "$(no-shell)"]
    assert launcher.launch(arguments, repository=repository, runner=runner, platform=platform) == 0
    assert calls[0] == (
        [str(python), "-c", launcher.DEPENDENCY_PROBE],
        dict(cwd=str(repository), check=True, capture_output=True, text=True),
    )
    assert calls[1] == (
        [str(python), "-m", "streamlit", "run", str(repository / "streamlit_app.py"),
         "--server.address=localhost", "--browser.gatherUsageStats=false", *arguments],
        dict(cwd=str(repository), check=False),
    )
    # No replacement environment: explicitly configured DB/provider settings survive.
    assert all("env" not in options and "shell" not in options for _, options in calls)


def test_launch_resolves_script_location_from_unrelated_directory(repository, tmp_path, monkeypatch):
    install_interpreter(repository)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(launcher, "__file__", str(repository / "scripts" / "run.py"))
    calls = []

    def runner(arguments, **options):
        calls.append(options)
        return subprocess.CompletedProcess(arguments, 0)

    assert launcher.launch(runner=runner, platform="posix") == 0
    assert all(options["cwd"] == str(repository) for options in calls)
    assert list(elsewhere.iterdir()) == []


def test_missing_environment_has_setup_hint_without_dispatch(repository):
    def unexpected(*args, **kwargs):
        pytest.fail("must not dispatch without local Python")

    with pytest.raises(launcher.LaunchError, match=r"Local environment is missing.*python3 scripts/setup.py.*py -3.12"):
        launcher.launch(repository=repository, runner=unexpected)


@pytest.mark.parametrize("failure", [
    subprocess.CalledProcessError(1, ["python"]), FileNotFoundError(), PermissionError(),
])
def test_missing_dependencies_or_broken_interpreter_has_setup_hint(repository, failure):
    install_interpreter(repository)
    calls = []

    def runner(arguments, **options):
        calls.append(arguments)
        raise failure

    with pytest.raises(launcher.LaunchError, match=r"runtime dependencies are unavailable.*scripts/setup.py"):
        launcher.launch(repository=repository, runner=runner, platform="posix")
    assert len(calls) == 1


def test_missing_app_explains_incomplete_copy(tmp_path):
    with pytest.raises(launcher.LaunchError, match="complete repository copy"):
        launcher.launch(repository=tmp_path)


@pytest.mark.parametrize("status", [0, 2, 17])
def test_streamlit_exit_status_is_preserved(repository, status, capsys):
    install_interpreter(repository)

    def runner(arguments, **options):
        return subprocess.CompletedProcess(arguments, 0 if "-c" in arguments else status)

    assert launcher.launch(repository=repository, runner=runner, platform="posix") == status
    error = capsys.readouterr().err
    assert (f"exited with status {status}" in error) if status else error == ""


def test_server_spawn_error_is_actionable(repository):
    install_interpreter(repository)

    def runner(arguments, **options):
        if "-c" not in arguments:
            raise PermissionError()
        return subprocess.CompletedProcess(arguments, 0)

    with pytest.raises(launcher.LaunchError, match="Could not start Streamlit.*permissions"):
        launcher.launch(repository=repository, runner=runner, platform="posix")


def test_main_forwards_cli_help_and_reports_errors(monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(launcher.sys, "argv", ["run.py", "--help"])
    monkeypatch.setattr(launcher, "launch", lambda arguments: seen.append(arguments) or 0)
    assert launcher.main() == 0
    assert seen == [["--help"]]

    def fail(arguments):
        raise launcher.LaunchError("run setup")

    monkeypatch.setattr(launcher, "launch", fail)
    assert launcher.main([]) == 1
    assert "Launch failed: run setup" in capsys.readouterr().err


def test_keyboard_interrupt_has_conventional_exit(monkeypatch):
    def interrupt(arguments):
        raise KeyboardInterrupt()

    monkeypatch.setattr(launcher, "launch", interrupt)
    assert launcher.main([]) == 130


@pytest.mark.parametrize("missing", [False, True])
def test_demo_bootstraps_only_if_needed(monkeypatch, missing):
    calls = []
    arguments = ["--server.port=8574", "--", "argument with spaces"]

    def launch(args):
        calls.append(("launch", args))
        if missing and len(calls) == 1:
            raise launcher.EnvironmentMissing("missing dependencies")
        return 0

    monkeypatch.setattr(launcher, "launch", launch)
    monkeypatch.setattr(launcher, "setup", lambda: calls.append(("setup", None)))
    assert launcher.main(arguments, auto_setup=True) == 0
    expected = [("launch", arguments)]
    if missing:
        expected.extend([("setup", None), ("launch", arguments)])
    assert calls == expected


def test_demo_rechecks_broken_environment_once(monkeypatch, capsys):
    installs = []

    def fail(args):
        raise launcher.EnvironmentMissing("unusable dependencies")

    monkeypatch.setattr(launcher, "launch", fail)
    monkeypatch.setattr(launcher, "setup", lambda: installs.append(True))
    assert launcher.main([], auto_setup=True) == 1
    assert installs == [True]
    assert "unusable dependencies" in capsys.readouterr().err


def test_demo_does_not_install_after_unrelated_failure(monkeypatch, capsys):
    def fail(args):
        raise launcher.LaunchError("missing app")

    monkeypatch.setattr(launcher, "launch", fail)
    monkeypatch.setattr(launcher, "setup", lambda: pytest.fail("unexpected installation"))
    assert launcher.main([], auto_setup=True) == 1
    assert "missing app" in capsys.readouterr().err


def test_demo_reports_setup_errors_without_traceback(monkeypatch, capsys):
    def launch(args):
        raise launcher.EnvironmentMissing("missing dependencies")

    def fail():
        raise launcher.SetupError("unsupported version")

    monkeypatch.setattr(launcher, "launch", launch)
    monkeypatch.setattr(launcher, "setup", fail)
    assert launcher.main([], auto_setup=True) == 1
    assert capsys.readouterr().err == "Launch failed: unsupported version\n"
