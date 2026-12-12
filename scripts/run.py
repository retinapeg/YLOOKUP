"""Launch the local Streamlit app without activating a virtual environment."""

from pathlib import Path
import subprocess
import sys

if __package__:
    from .setup import SUPPORTED_VERSIONS, VERSION_PROBE, SetupError, setup, venv_python
else:
    from setup import SUPPORTED_VERSIONS, VERSION_PROBE, SetupError, setup, venv_python


# Run in the target environment. Check the declared ranges without invoking pip
# or importing embedding models. `packaging` is a dependency of Streamlit.
DEPENDENCY_PROBE = VERSION_PROBE + f"""
from importlib.metadata import version
from packaging.requirements import Requirement
if sys.version_info[:2] not in {sorted(SUPPORTED_VERSIONS)!r}:
    sys.exit(1)
for line in Path("requirements.txt").read_text(encoding="utf-8").splitlines():
    spec = line.partition("#")[0].strip()
    if spec:
        requirement = Requirement(spec)
        if requirement.marker is None or requirement.marker.evaluate():
            if version(requirement.name) not in requirement.specifier:
                sys.exit(1)
import streamlit, pandas, pydantic, pypdf, openpyxl, numpy
"""


class LaunchError(Exception):
    """An actionable local launch failure."""


class EnvironmentMissing(LaunchError):
    """Only this kind of launch failure can trigger automatic installation."""


def launch(arguments=(), *, repository=None, runner=None, platform=None):
    root = Path(repository).resolve() if repository is not None else Path(__file__).resolve().parents[1]
    python = venv_python(root / ".venv", platform)
    app = root / "streamlit_app.py"
    hint = (
        f'From "{root}", run python3 scripts/setup.py (macOS/Linux) '
        "or py -3.12 scripts/setup.py (Windows; python scripts/setup.py also works)."
    )
    if not app.is_file():
        raise LaunchError(f"Missing {app}. Use a complete repository copy.")
    if not python.is_file():
        raise EnvironmentMissing(f"Local environment is missing. {hint}")
    runner = subprocess.run if runner is None else runner
    try:
        runner(
            [str(python), "-c", DEPENDENCY_PROBE], cwd=str(root),
            check=True, capture_output=True, text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise EnvironmentMissing(f"Local interpreter or runtime dependencies are unavailable. {hint}") from exc
    command = [
        str(python), "-m", "streamlit", "run", str(app),
        "--server.address=localhost", "--browser.gatherUsageStats=false",
        *arguments,
    ]
    try:
        result = runner(command, cwd=str(root), check=False)
    except OSError as exc:
        raise LaunchError(f"Could not start Streamlit. Check executable permissions. {hint}") from exc
    if result.returncode:
        print(f"Streamlit exited with status {result.returncode}; see its output above.", file=sys.stderr)
    return result.returncode


def main(arguments=None, *, auto_setup=False):
    arguments = sys.argv[1:] if arguments is None else arguments
    try:
        try:
            return launch(arguments)
        except EnvironmentMissing:
            if not auto_setup:
                raise
            setup()
            return launch(arguments)
    except (LaunchError, SetupError) as exc:
        print(f"Launch failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
