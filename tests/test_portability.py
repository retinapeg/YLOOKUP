"""Relocation proof using installed dependencies, never a network installation."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import venv

import pytest


ROOT = Path(__file__).resolve().parents[1]
# Positive source allowlist: no recursive repository copy, environment, secrets,
# VCS metadata, caches, database, generators, or prior evaluation output.
SOURCE_FILES = (
    "streamlit_app.py", "requirements.txt", "scripts/setup.py", "scripts/run.py", "scripts/demo.py",
    ".streamlit/config.toml", ".streamlit/fundops.css", "data/fund_record.json",
    "data/gold/capital_call_reconciliation.json",
    "data/gold/capital_call_reconciliation.schema.json",
    "data/evals/investor_register.csv", "data/evals/investor_register.xlsx",
    "data/demo/northstar_growth_fund_ii/capital_call_notice.pdf",
    "data/demo/northstar_growth_fund_ii/capital_call_notice.txt",
    "data/demo/northstar_growth_fund_ii/expected_canonical_record.json",
    "data/demo/northstar_growth_fund_ii/gold_label.json",
    "data/demo/northstar_growth_fund_ii/investor_register.xlsx",
    "data/demo/northstar_growth_fund_ii/investor_register.csv",
    "data/sample_documents/matching_capital_call.pdf",
    "data/sample_documents/matching_capital_call.txt",
    "data/sample_documents/discrepancy_capital_call.pdf",
    "data/sample_documents/discrepancy_capital_call.txt",
)
SOURCE_PATTERNS = ("app/*.py", "app/evals/*.py", "data/evals/notices/cc-*.txt")


def copy_sources(destination):
    sources = {ROOT / name for name in SOURCE_FILES}
    for pattern in SOURCE_PATTERNS:
        sources.update(path for path in ROOT.glob(pattern) if not path.name.startswith("."))
    for source in sorted(sources):
        assert source.is_file() and not source.is_symlink(), source
        target = destination / source.relative_to(ROOT)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    return {str(path.relative_to(ROOT)) for path in sources}


# -I ignores inherited PYTHONPATH/user site; insert only the relocated source.
# Install the guard before app/Streamlit imports, including their worker threads.
PROBE = r'''
import json, os, pathlib, runpy, socket, sys, time
root = pathlib.Path(sys.argv[1]).resolve()
phase = sys.argv[2]
sys.path.insert(0, str(root))
attempts = []
def guard(event, arguments):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg"}:
        attempts.append(event)
        raise RuntimeError("network disabled in portability proof")
sys.addaudithook(guard)
try:
    socket.getaddrinfo("offline-guard.invalid", 443)
except RuntimeError:
    pass
assert attempts == ["socket.getaddrinfo"]
attempts.clear()
assert "OPENAI_API_KEY" not in os.environ and "ANTHROPIC_API_KEY" not in os.environ
started = time.monotonic()
def checkpoint(name):
    print(json.dumps({"phase": name, "elapsed_seconds": round(time.monotonic() - started, 3)}), flush=True)
checkpoint("starting_" + phase)
import app
assert pathlib.Path(app.__file__).resolve() == root / "app" / "__init__.py"
checkpoint("copied_app_imported")
if phase == "ui":
    from decimal import Decimal
    from streamlit.testing.v1 import AppTest
    from app.answers import answer_question
    from app.ingestion import ingest_bytes
    from app.register import parse_register
    from app.retrieval import HybridIndex
    from app.storage import AuditStore
    checkpoint("streamlit_imported")
    ui = AppTest.from_file(str(root / "streamlit_app.py"), default_timeout=20).run()
    checkpoint("initial_ui_loaded")
    assert not list(ui.exception), list(ui.exception)
    next(b for b in ui.button if b.key == "load_northstar").click().run()
    checkpoint("demo_loaded")
    assert not list(ui.exception), list(ui.exception)
    report = ui.session_state.report
    assert len(report.exceptions) == 2
    assert {item.field for item in report.exceptions} == {"capital_call_amount", "due_date"}
    amount = next(item for item in report.exceptions if item.field == "capital_call_amount")
    assert amount.expected == Decimal("625000")
    assert amount.observed == Decimal("650000")
    assert amount.difference == Decimal("25000")
    assert ui.session_state.review_report.findings
    register = pathlib.Path(ui.session_state.register_path)
    assert register.is_relative_to(root) and register.is_file()
    row = next(r for r in parse_register(register.name, register.read_bytes())
               if r.record.case_id == report.case_id)
    assert row.evidence["capital_call_amount"].cell == "I2"
    assert row.record.capital_call_amount == amount.expected
    notice = register.parent / "capital_call_notice.pdf"
    source = ingest_bytes(notice.name, notice.read_bytes())
    index = HybridIndex.build_sparse([source])
    question = "What is the capital call amount?"
    chunks = [hit.chunk for hit in index.search(question, mode="bm25")]
    answer = answer_question(question, chunks)
    assert answer.value == amount.observed and answer.currency == "GBP"
    assert answer.citation.document_id == source.document_id
    assert any(answer.citation.chunk_id == chunk.chunk_id and answer.citation.quote in chunk.text
               for chunk in chunks)
    refusal = answer_question("Who audits the fund?", chunks)
    assert refusal.value is None and refusal.citation is None and refusal.abstention_reason
    checkpoint("register_and_retrieval_verified")
    db = pathlib.Path(os.environ["FUNDOPS_DB_PATH"])
    assert db.is_relative_to(root) and db.is_file()
    assert AuditStore(db).list_events() == []
elif phase == "evals":
    output = root / "fresh-evaluation.json"
    assert not output.exists()
    sys.argv = ["python -m app.evals", "--mode", "fixture", "--fail-on-regression", "--output", str(output)]
    try:
        runpy.run_module("app.evals", run_name="__main__")
    except SystemExit as exc:
        assert exc.code == 0, exc.code
    assert output.is_file()
    report = json.loads(output.read_text())
    assert report["run"]["mode"] == "fixture"
    assert report["run"]["git_commit"] is None
    assert report["summary"]["operating"]["model_calls"]["count"] == 0
    assert len(report["cases"]) == 27
else:
    raise AssertionError(phase)
for name, module in tuple(sys.modules.items()):
    if name == "app" or name.startswith("app."):
        assert pathlib.Path(module.__file__).resolve().is_relative_to(root), name
assert attempts == [], attempts
checkpoint(phase + "_passed_without_network")
'''


def test_clean_copy_demo_and_fixture_evals_without_keys_or_network(tmp_path):
    root = tmp_path / "relocated source with spaces"
    copied = copy_sources(root)
    assert {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()} == copied
    assert not any(part in {".git", ".venv", "__pycache__", "node_modules"}
                   for name in copied for part in Path(name).parts)
    assert not any(Path(name).suffix in {".db", ".pyc"} or Path(name).name in
                   {".env", "secrets.toml", "eval_results.json"} for name in copied)
    runtime = root / "runtime"
    runtime.mkdir()
    # Keep only platform essentials, never inherit provider keys/configuration.
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "LANG") if key in os.environ}
    env.update(
        HOME=str(runtime), USERPROFILE=str(runtime), TMPDIR=str(runtime), TMP=str(runtime), TEMP=str(runtime),
        XDG_CACHE_HOME=str(runtime), PYTHONDONTWRITEBYTECODE="1",
        FUNDOPS_DB_PATH=str(runtime / "audit.db"),
        STREAMLIT_BROWSER_GATHER_USAGE_STATS="false",
        GIT_CEILING_DIRECTORIES=str(root.parent),
    )
    for phase in ("ui", "evals"):
        started = time.monotonic()
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-B", "-c", PROBE, str(root), phase],
                cwd=root, env=env, capture_output=True, text=True, timeout=90,
            )
        except subprocess.TimeoutExpired as exc:
            # Retain partial startup output even when a child never finishes.
            diagnostics = f"{phase} timed out after {time.monotonic() - started:.3f}s\n{exc.stdout!r}\n{exc.stderr!r}"
            (runtime / f"{phase}-diagnostics.txt").write_text(diagnostics, encoding="utf-8")
            pytest.fail(diagnostics)
        diagnostics = (
            f"{phase}: exit={result.returncode}, elapsed={time.monotonic() - started:.3f}s\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
        (runtime / f"{phase}-diagnostics.txt").write_text(diagnostics, encoding="utf-8")
        assert result.returncode == 0, diagnostics
        assert phase + "_passed_without_network" in result.stdout, diagnostics
    report = json.loads((root / "fresh-evaluation.json").read_text())
    assert report["summary"]["regression_gates"]["passed"] is True


@pytest.mark.parametrize("invocation", [["scripts/run.py"], ["-m", "scripts.run"]])
def test_launcher_real_entrypoint_from_clean_copy_reports_missing_setup(tmp_path, invocation):
    root = tmp_path / "copy with spaces"
    copy_sources(root)
    elsewhere = tmp_path / "unrelated"
    elsewhere.mkdir()
    # Direct script mode must work from an unrelated cwd; module mode uses copy cwd.
    arguments = [str(root / invocation[0])] if len(invocation) == 1 else invocation
    result = subprocess.run(
        [sys.executable, "-B", *arguments],
        cwd=elsewhere if len(invocation) == 1 else root,
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 1
    assert "Local environment is missing" in result.stderr
    assert "scripts/setup.py" in result.stderr
    assert "Traceback" not in result.stderr
    assert list(elsewhere.iterdir()) == []


def test_demo_reuses_prepared_copy_without_installing_or_starting_server(tmp_path):
    root = tmp_path / "copy with spaces"
    copy_sources(root)
    # Expose only installed packages to the fresh interpreter. There is no pip
    # inside the new environment and installation outside it would be a bug.
    venv.EnvBuilder(with_pip=False).create(root / ".venv")
    package_dirs = [p for p in sys.path if Path(p).name in {"site-packages", "dist-packages"}]
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "LANG") if key in os.environ}
    env.update(
        PYTHONPATH=os.pathsep.join(package_dirs), PYTHONDONTWRITEBYTECODE="1",
        PIP_NO_INDEX="1", HOME=str(tmp_path), USERPROFILE=str(tmp_path),
        TMPDIR=str(tmp_path), TMP=str(tmp_path), TEMP=str(tmp_path),
    )
    result = subprocess.run(
        [sys.executable, "-B", str(root / "scripts" / "demo.py"), "--help"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--server.port" in result.stdout
    assert "Installing requirements" not in result.stdout
    # A changed dependency range must invalidate readiness even if its import
    # still works. The explicit run-only entry point must never invoke pip.
    (root / "requirements.txt").write_text("streamlit<0\n", encoding="utf-8")
    stale = subprocess.run(
        [sys.executable, "-B", str(root / "scripts" / "run.py"), "--help"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20,
    )
    assert stale.returncode == 1
    assert "scripts/setup.py" in stale.stderr
    assert "Installing requirements" not in stale.stdout
