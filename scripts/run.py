"""Launch the local Streamlit app without activating a virtual environment."""

from pathlib import Path
import subprocess
import sys

if __package__:
    from .setup import venv_python
else:
    from setup import venv_python


DEPENDENCY_PROBE = "import streamlit, pandas, pydantic, pypdf"


class LaunchError(Exception):
    """An actionable local launch failure."""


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
        raise LaunchError(f"Local environment is missing. {hint}")
    runner = subprocess.run if runner is None else runner
    try:
        runner(
            [str(python), "-c", DEPENDENCY_PROBE], cwd=str(root),
            check=True, capture_output=True, text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise LaunchError(f"Local interpreter or runtime dependencies are unavailable. {hint}") from exc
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


def main(arguments=None):
    try:
        return launch(sys.argv[1:] if arguments is None else arguments)
    except LaunchError as exc:
        print(f"Launch failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
