"""Opt-in bounded extraction check with a signed-in Claude Code subscription.

Run only on the three pinned, synthetic notices. The production parser validates
each proposed field. The offline benchmark never imports or invokes this module.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from app.evals import EvaluationConfig, run_evaluation
from app.evals.__main__ import print_summary
from app.evals.runner import write_evaluation_results
from app.evals.schema import load_gold_dataset
from app.evals.telemetry import InstrumentedOpenAIExtractor
from app.extraction import OPENAI_EXTRACTION_SYSTEM_PROMPT

# Deliberately small and fixed. No uploads, command-line paths or external data.
NOTICES = {
    "CC-001": "f28adfe8019ef44b06da9716cb2829789d69d76aba9080e8e82c4be98dfa8b19",
    "CC-002": "20986981a851421ca57e505b20b5ae974fd11d70cdab5a438e343d202ab97e32",
    "CC-012": "580c8432c5a0a1706ba09f59e745006275f061d449c451f83994f5b3b1b48e29",
}
OUTPUT = Path(".rag_index/live-extraction.json")


class SubscriptionTransport:
    """One print-only turn per notice, no tools, no saved session or retries."""

    def __init__(self, directory: str) -> None:
        self.directory = directory
        self.calls = 0
        self.failed = False
        self.models: set[str] = set()

    def _invoke(self, args: list[str], prompt: str = "") -> dict:
        response = subprocess.run(
            ["claude", *args], input=prompt, cwd=self.directory,
            check=True, capture_output=True, text=True, timeout=90,
        )
        return json.loads(response.stdout)

    def check_access(self) -> None:
        if any(os.getenv(key) for key in (
            "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
            "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
        )):
            raise RuntimeError("This probe only accepts an existing subscription")
        state = self._invoke(["auth", "status", "--json"])
        if not (state.get("loggedIn") and state.get("authMethod") == "claude.ai"
                and state.get("subscriptionType") in {"max", "pro", "team", "enterprise"}):
            raise RuntimeError("Existing subscription unavailable")

    def __call__(self, prompt: str) -> dict:
        if self.failed or self.calls >= len(NOTICES) or len(prompt) > 12000:
            raise RuntimeError("Probe stopped")
        self.calls += 1
        self.failed = True  # fail closed on timeouts or provider errors
        result = self._invoke([
            "--print", "--model", "haiku", "--max-turns", "1",
            "--max-budget-usd", "0.20", "--output-format", "json",
            "--no-session-persistence", "--disable-slash-commands",
            "--tools", "", "--strict-mcp-config", "--setting-sources", "",
            "--system-prompt", OPENAI_EXTRACTION_SYSTEM_PROMPT,
        ], prompt)
        if result.get("is_error") or not isinstance(result.get("result"), str):
            raise RuntimeError("Invalid response")
        self.models.update(result.get("modelUsage", {}))
        usage = result.get("usage", {})
        # Report actual CLI totals including cache reads and writes when provided.
        if "input_tokens" in usage:
            usage["input_tokens"] += sum(
                usage.get(key, 0) for key in ("cache_read_input_tokens", "cache_creation_input_tokens")
            )
        self.failed = False
        return {"choices": [{"message": {"content": result["result"]}}], "usage": usage}


class PinnedExtractor(InstrumentedOpenAIExtractor):
    """Bind the actual bytes sent to the verified, synthetic inputs."""

    def extract(self, path, *, case_id=None):
        snapshot = Path(path).read_bytes()
        if hashlib.sha256(snapshot).hexdigest() != NOTICES.get(case_id):
            raise ValueError("Unrecognized synthetic notice")
        return super().extract(path, case_id=case_id, content=snapshot)


def main() -> int:
    dataset = load_gold_dataset()
    for case_id, digest in NOTICES.items():
        source = dataset.case(case_id).primary_document
        if not dataset.synthetic or hashlib.sha256(source.path.read_bytes()).hexdigest() != digest:
            raise ValueError("Unexpected input. Live evaluation cancelled.")
    with TemporaryDirectory(prefix="fundops-eval-") as folder:
        transport = SubscriptionTransport(folder)
        try:
            transport.check_access()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            print("Live evaluation outstanding. Signed-in subscription unavailable.", file=sys.stderr)
            return 2
        extractor = PinnedExtractor(transport=transport, model="claude-code:haiku")
        report = run_evaluation(
            EvaluationConfig(mode="model", case_ids=tuple(NOTICES), output_path=None),
            extractor=extractor, write_output=False,
        )
    report["run"].update({
        "base_url": None, "temperature": None, "transport": "Claude Code print",
        "provider_models": sorted(transport.models), "cli_invocations": transport.calls,
    })
    report["limitations"].append(
        "Three synthetic notices via a tool-free CLI transport. The OpenAI-compatible "
        "extraction method describes the parser contract. No OpenAI endpoint was used."
    )
    write_evaluation_results(report, OUTPUT)
    print_summary(report, OUTPUT)
    successes = report["summary"]["operating"]["model_calls"]["successful"]
    coverage = report["summary"]["model_success_subset"]["all_labelled_field_coverage"]
    if successes != len(NOTICES) or not coverage["numerator"]:
        print("Live evaluation incomplete. Inspect coverage and fallback counts.", file=sys.stderr)
        return 1
    return 0 if report["summary"]["regression_gates"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
