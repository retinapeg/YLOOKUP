"""Bootstrap the repository-local environment using only the standard library."""

import os
from pathlib import Path
import subprocess
import sys


SUPPORTED_VERSIONS = {(3, 11), (3, 12)}
# A stray executable under .venv/bin is not evidence of a virtual environment.
# Verify the active prefix before running pip, without resolving the Python symlink.
VERSION_PROBE = """
from pathlib import Path
import sys
if sys.prefix == sys.base_prefix or not Path(sys.prefix).samefile('.venv'):
    sys.exit(1)
print('%s.%s' % sys.version_info[:2])
"""


class SetupError(Exception):
    """An actionable bootstrap failure, suitable for display without a traceback."""


def venv_python(directory, platform=None):
    """Return the native interpreter path without resolving its venv symlink."""
    if (os.name if platform is None else platform) == "nt":
        return Path(directory) / "Scripts" / "python.exe"
    return Path(directory) / "bin" / "python"


def validate_version(version):
    if tuple(version[:2]) not in SUPPORTED_VERSIONS:
        detected = ".".join(str(part) for part in version[:2])
        raise SetupError(
            f"Python {detected} is unsupported. Install Python 3.11 or 3.12 "
            "(3.12 recommended), then rerun scripts/setup.py with that interpreter."
        )


def setup(repository=None, *, runner=None, version=None, executable=None, platform=None):
    """Create/reuse .venv and install the checked-in requirements.

    The injected runner allows tests to inspect dispatch without installing packages.
    Existing environments are never cleared, and their Python version is checked.
    """
    validate_version(sys.version_info if version is None else version)
    root = Path(repository).resolve() if repository is not None else Path(__file__).resolve().parents[1]
    requirements = root / "requirements.txt"
    if not requirements.is_file():
        raise SetupError(f"Missing {requirements}. Use a complete repository copy, then rerun setup.")
    runner = subprocess.run if runner is None else runner
    executable = sys.executable if executable is None else executable
    environment = root / ".venv"
    python = venv_python(environment, platform)
    if environment.is_symlink():
        raise SetupError("Cannot install into a linked .venv. Use a local virtual environment.")
    staging = environment / "setup-tmp"
    try:
        staging.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SetupError(f"Cannot create {staging}. Check repository write permissions.") from exc
    env = os.environ.copy()
    for key in ("PYTHONHOME", "PYTHONPATH", "PIP_PREFIX", "PIP_TARGET", "PIP_USER", "PIP_ROOT"):
        env.pop(key, None)
    env.update(
        TMPDIR=str(staging), TMP=str(staging), TEMP=str(staging),
        PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INPUT="1", PYTHONNOUSERSITE="1",
    )

    def run(arguments, hint, *, capture=False):
        try:
            return runner(
                arguments, cwd=str(root), env=env, check=True,
                capture_output=capture, text=True,
            )
        except subprocess.CalledProcessError as exc:
            raise SetupError(f"{hint} Command exited with status {exc.returncode}.") from exc
        except OSError as exc:
            raise SetupError(f"{hint} Could not start the command; check executable permissions and paths.") from exc

    if not python.is_file():
        print(f"Creating virtual environment: {environment}", flush=True)
        run(
            [str(executable), "-m", "venv", str(environment)],
            "Virtual environment creation failed. Install Python's venv/ensurepip support "
            "(on Debian/Ubuntu, install the matching python3-venv package; on macOS/Windows, "
            "repair or install Python from python.org), then rerun setup. "
            "An incomplete .venv is preserved.",
        )
        if not python.is_file():
            raise SetupError(
                f"Virtual environment interpreter missing at {python}. "
                "Repair Python's venv/ensurepip installation and rerun setup."
            )
    else:
        print(f"Reusing virtual environment: {environment}", flush=True)

    result = run(
        [str(python), "-c", VERSION_PROBE],
        "Cannot run the existing .venv interpreter. Repair the base Python installation "
        "or rename .venv to keep a backup, then rerun setup.", capture=True,
    )
    try:
        existing_version = tuple(int(part) for part in result.stdout.strip().split("."))
        validate_version(existing_version)
    except (ValueError, SetupError) as exc:
        raise SetupError(
            "The .venv interpreter must be Python 3.11 or 3.12. "
            "Rename .venv to keep a backup, then rerun setup with a supported Python."
        ) from exc
    run(
        [str(python), "-m", "pip", "--version"],
        f"pip is missing or unusable in .venv. Run \"{python}\" -m ensurepip --upgrade "
        "and rerun setup; if ensurepip is unavailable, repair your Python installation.",
        capture=True,
    )
    print("Installing requirements (network access may be needed)...", flush=True)
    run(
        [str(python), "-m", "pip", "--no-cache-dir", "install", "-r", str(requirements)],
        "Dependency installation failed. Check the pip output above, network/index access "
        "and available disk space, then rerun setup. The existing .venv is preserved.",
    )
    print(f"Setup complete. Environment interpreter: {python}", flush=True)
    return python


def main():
    try:
        setup()
    except SetupError as exc:
        print(f"Setup failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
