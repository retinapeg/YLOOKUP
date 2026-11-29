# FundOps Control Room (YLOOKUP)

A hackathon build that checks a fund's capital-call notice against its investor register: a model may read the notice, but code does the arithmetic and a person clears every break.

**Result:** On a 27-case synthetic test set, the rule-based path extracted 267 of 270 fields exactly and found all 12 gold exceptions, with no model calls.

**Status:** Hackathon prototype (September 2026). All data is fictional.

- In model mode, a field is kept only if its quoted evidence actually appears on the page it cites.
- Model mode is unevaluated, and the reviewer misses issues that need more than one field's context.

## Quick start

Install **Python 3.12** (recommended; selected by CI) or **3.11**, then download or
clone this repository. Setup accepts these two versions; newer Python versions
have not been validated against the current dependency ranges. Get the installer
from [python.org](https://www.python.org/downloads/) for macOS or Windows (enable
the Python launcher/PATH option on Windows). On Linux, install Python 3.11/3.12
and its matching `venv` package through your distribution's package manager.
Check the version with `python3 --version` or `py -3.12 --version` on Windows.

From the repository directory on macOS or Linux:

```sh
python3 scripts/setup.py
python3 scripts/run.py
# Optional equivalent, if Make is installed:
make setup
make run
```

On Windows, using the Python launcher:

```powershell
py -3.12 scripts/setup.py
py -3.12 scripts/run.py
# Or, if python selects Python 3.11 or 3.12:
python scripts/setup.py
python scripts/run.py
```

The stdlib-only script creates or reuses `.venv`, validates its interpreter, and
installs `requirements.txt` with pip caching disabled. Initial installation needs
internet access; no model keys, Node, Make, activation, or fixture generation are
required. Repeating setup preserves the environment and checks the same dependency
ranges; it does not lock exact package versions. Installation staging stays under
`.venv/setup-tmp`. You can invoke the script by its full path from another working
directory. For Make, select another Python executable with `make setup PYTHON=python3.12`.

Open **http://localhost:8501** and click **Load Demo Case** to load the synthetic
Northstar notice, deterministic controls, evidence review and two exceptions.
**Load Clean Match** demonstrates a matching notice. The default extraction and
review paths are offline and require no keys; keep the optional AI extraction
checkbox off. A passing control is not a human approval. Stop the server with
Ctrl+C in its terminal.

The launcher always uses the repository's `.venv` and works when invoked by full
path from another directory. It binds to localhost and disables usage telemetry.
Streamlit options can be passed through, for example
`python3 scripts/run.py --server.port=8502` (Windows: `py -3.12` instead of
`python3`); use `--help` for Streamlit's options. If the port is busy, choose a
different port and open its localhost URL.

Human decisions are stored in `data/fundops.db` by default. To use a different
local SQLite file, set `FUNDOPS_DB_PATH` before launching:

```sh
# macOS/Linux
FUNDOPS_DB_PATH="/absolute/path/to/audit.db" python3 scripts/run.py
```

```powershell
# Windows PowerShell
$env:FUNDOPS_DB_PATH = "C:\path\to\audit.db"
py -3.12 scripts/run.py
```

Choose a writable location. Relative database paths resolve from the repository
when using the launcher. A missing local environment or unavailable runtime
dependencies produces a setup hint; rerun setup to repair an incomplete install.

If setup reports missing `venv`/`ensurepip`, install the matching `python3-venv`
package on Debian/Ubuntu, or repair your Python installation on macOS/Windows.
For a failed dependency install, check the displayed pip error and network access,
then rerun setup. An incompatible existing `.venv` should be renamed as a backup
before rerunning with a supported Python; setup never clears it automatically.

Bootstrap and launch dispatch for Windows and POSIX are unit tested. A clean
source-copy test loads the Streamlit demo and runs fixture evaluation in a path
with spaces, with no keys or network, using the installed dependencies. This
proves relocation, not a fresh dependency installation on every OS. Local
installation has been exercised on macOS with Python 3.11; native Windows/Linux
installation is not yet verified. No fixture generation or Node is needed.

## Offline agent runner (Python API)

`app.agent.run_document(path, fund_record)` runs a fixed six-step plan: validate,
extract, normalize, reconcile, independently review, and build an exception queue.
Pass an explicit canonical `FundRecord`; see the
[API contract](docs/AGENT_CONTRACTS.md#agent-planning-and-sequential-execution).
It retains typed evidence and abstentions, enforces attempted-step limits and a
cooperative deadline, and stops for human review when controls or the reviewer
raise an exception. Completion never approves a decision or writes human audit rows.

Each run appends evidence-free events to `data/agent_traces.jsonl` by default
(override with `trace_path`). A trace-write failure stops execution and is reported
in the result. Inspect `result.state.terminal_reason` even when the queue is empty.
This is currently one offline pass: retries, a shared OpenAI/Anthropic interface,
`python -m app.agent run <file>`, and a Streamlit Run agent button remain unfinished.
The existing demo buttons continue to use their existing workflow. See the
[overnight results and remaining work](docs/OVERNIGHT_BACKLOG.md#overnight-results).

[Technical details →](docs/GUIDE.md)
