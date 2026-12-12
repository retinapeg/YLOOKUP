"""Bootstrap dispatch tests: no network, package installation, or shell execution."""

from pathlib import Path
import subprocess

import pytest

from scripts import setup as bootstrap


class FakeRunner:
    def __init__(self, *, platform="posix", version="3.12", failure=None, create=True):
        self.platform = platform
        self.version = version
        self.failure = failure
        self.create = create
        self.calls = []

    def __call__(self, arguments, **kwargs):
        self.calls.append((arguments, kwargs))
        if self.failure is not None:
            self.failure(arguments)
        if arguments[1:3] == ["-m", "venv"] and self.create:
            interpreter = bootstrap.venv_python(arguments[3], self.platform)
            interpreter.parent.mkdir(parents=True, exist_ok=True)
            interpreter.touch()
        stdout = self.version if arguments[1] == "-c" else "pip test version"
        return subprocess.CompletedProcess(arguments, 0, stdout=stdout)


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "repository with spaces"
    root.mkdir()
    (root / "requirements.txt").write_text("pytest>=8,<9\n")
    return root


def dispatch(repository, runner, **kwargs):
    return bootstrap.setup(
        repository, runner=runner, version=(3, 12, 0),
        executable="/bootstrap path/python", platform=runner.platform, **kwargs,
    )


@pytest.mark.parametrize("platform,parts", [
    ("posix", ("bin", "python")), ("nt", ("Scripts", "python.exe")),
])
def test_native_interpreter_paths(tmp_path, platform, parts):
    assert bootstrap.venv_python(tmp_path, platform) == tmp_path.joinpath(*parts)


@pytest.mark.parametrize("platform", ["posix", "nt"])
def test_fresh_and_repeated_setup_dispatch_with_spaces(repository, platform):
    runner = FakeRunner(platform=platform)
    interpreter = dispatch(repository, runner)
    assert interpreter == bootstrap.venv_python(repository / ".venv", platform)
    assert [args for args, _ in runner.calls] == [
        ["/bootstrap path/python", "-m", "venv", str(repository / ".venv")],
        [str(interpreter), "-c", bootstrap.VERSION_PROBE],
        [str(interpreter), "-m", "pip", "--version"],
        [str(interpreter), "-m", "pip", "--no-cache-dir", "install", "-r",
         str(repository / "requirements.txt")],
    ]
    marker = repository / ".venv" / "preserved.txt"
    marker.write_text("keep existing environment")
    runner.calls.clear()
    assert dispatch(repository, runner) == interpreter
    assert len(runner.calls) == 3
    assert not any("venv" in args for args, _ in runner.calls)
    assert marker.read_text() == "keep existing environment"
    for arguments, options in runner.calls:
        assert isinstance(arguments, list)
        assert options["cwd"] == str(repository)
        assert options["check"] is True
        assert options["text"] is True
        assert "shell" not in options
        for name in ("TMPDIR", "TMP", "TEMP"):
            assert options["env"][name] == str(repository / ".venv" / "setup-tmp")
        assert options["env"]["PIP_NO_INPUT"] == "1"
        assert options["env"]["PIP_DISABLE_PIP_VERSION_CHECK"] == "1"
    assert runner.calls[-1][1]["capture_output"] is False


def test_repository_resolves_from_script_not_working_directory(repository, tmp_path, monkeypatch):
    runner = FakeRunner()
    unrelated = tmp_path / "elsewhere"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    monkeypatch.setattr(bootstrap, "__file__", str(repository / "scripts" / "setup.py"))
    result = bootstrap.setup(runner=runner, version=(3, 11), platform="posix")
    assert result == repository / ".venv" / "bin" / "python"
    assert all(options["cwd"] == str(repository) for _, options in runner.calls)
    assert list(unrelated.iterdir()) == []


@pytest.mark.parametrize("version", [(2, 7), (3, 9), (3, 10), (3, 13), (3, 14), (4, 0)])
def test_rejected_python_versions_fail_before_any_dispatch(repository, version):
    runner = FakeRunner()
    with pytest.raises(bootstrap.SetupError, match="Install Python 3.11 or 3.12"):
        bootstrap.setup(repository, runner=runner, version=version)
    assert runner.calls == []
    assert not (repository / ".venv").exists()


@pytest.mark.parametrize("version", [(3, 11), (3, 12)])
def test_documented_python_versions_accepted(version):
    bootstrap.validate_version(version)


@pytest.mark.parametrize("version", ["3.10", "3.13", "not a version"])
def test_incompatible_reused_environment_does_not_install(repository, version):
    python = bootstrap.venv_python(repository / ".venv", "posix")
    python.parent.mkdir(parents=True)
    python.touch()
    runner = FakeRunner(version=version)
    with pytest.raises(bootstrap.SetupError, match="Rename .venv to keep a backup"):
        dispatch(repository, runner)
    assert len(runner.calls) == 1
    assert python.exists()


@pytest.mark.parametrize("returncode", [1, 2, 23])
def test_failing_installer_return_codes_are_actionable(repository, returncode):
    def fail_install(arguments):
        if "install" in arguments:
            raise subprocess.CalledProcessError(returncode, arguments)

    runner = FakeRunner(failure=fail_install)
    with pytest.raises(bootstrap.SetupError, match=f"Dependency installation failed.*status {returncode}"):
        dispatch(repository, runner)
    assert len(runner.calls) == 4
    assert bootstrap.venv_python(repository / ".venv", "posix").exists()


def test_missing_venv_or_ensurepip_has_platform_recovery_hint(repository):
    def fail_create(arguments):
        raise subprocess.CalledProcessError(1, arguments)

    runner = FakeRunner(failure=fail_create)
    with pytest.raises(bootstrap.SetupError, match="venv/ensurepip.*python3-venv"):
        dispatch(repository, runner)
    assert len(runner.calls) == 1


def test_successful_venv_command_without_interpreter_fails_clearly(repository):
    runner = FakeRunner(create=False)
    with pytest.raises(bootstrap.SetupError, match="interpreter missing"):
        dispatch(repository, runner)
    assert len(runner.calls) == 1


def test_missing_pip_stops_before_installation(repository):
    def fail_pip(arguments):
        if arguments[1:3] == ["-m", "pip"]:
            raise subprocess.CalledProcessError(1, arguments)

    runner = FakeRunner(failure=fail_pip)
    with pytest.raises(bootstrap.SetupError, match="pip is missing.*ensurepip --upgrade"):
        dispatch(repository, runner)
    assert len(runner.calls) == 3


def test_unlaunchable_interpreter_has_repair_hint(repository):
    def fail_probe(arguments):
        if arguments[1] == "-c":
            raise OSError("unlaunchable executable")

    runner = FakeRunner(failure=fail_probe)
    with pytest.raises(bootstrap.SetupError, match="Repair the base Python installation"):
        dispatch(repository, runner)
    assert len(runner.calls) == 2


def test_missing_requirements_stops_before_creation(tmp_path):
    runner = FakeRunner()
    with pytest.raises(bootstrap.SetupError, match="complete repository copy"):
        dispatch(tmp_path, runner)
    assert runner.calls == []
    assert not (tmp_path / ".venv").exists()


def test_unwritable_staging_reports_permissions(repository, monkeypatch):
    def fail_mkdir(*args, **kwargs):
        raise PermissionError("read-only directory")

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)
    runner = FakeRunner()
    with pytest.raises(bootstrap.SetupError, match="repository write permissions"):
        dispatch(repository, runner)
    assert runner.calls == []


def test_main_reports_failure_without_traceback(monkeypatch, capsys):
    def fail_setup():
        raise bootstrap.SetupError("actionable explanation")

    monkeypatch.setattr(bootstrap, "setup", fail_setup)
    assert bootstrap.main() == 1
    assert capsys.readouterr().err == "Setup failed: actionable explanation\n"


def test_main_reports_success(monkeypatch):
    monkeypatch.setattr(bootstrap, "setup", lambda: Path(".venv/bin/python"))
    assert bootstrap.main() == 0


def test_bootstrap_cannot_redirect_installation_outside_venv(repository, monkeypatch):
    redirects = ("PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_USER", "PYTHONHOME", "PYTHONPATH")
    for key in redirects:
        monkeypatch.setenv(key, "outside")
    runner = FakeRunner()
    dispatch(repository, runner)
    for _, kwargs in runner.calls:
        assert not set(redirects).intersection(kwargs["env"])
