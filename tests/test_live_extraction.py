"""The opt-in live check must stay bounded even with a working provider."""
from __future__ import annotations

import json

import pytest

from scripts import live_extraction as live


def test_cli_turn_limits_usage_and_provenance(monkeypatch, tmp_path):
    seen = []

    def invoke(args, prompt=""):
        seen.append((args, prompt))
        return {"result": "{}", "usage": {
            "input_tokens": 4, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 6,
            "output_tokens": 7,
        }, "modelUsage": {"provider-model": {}}}

    transport = live.SubscriptionTransport(str(tmp_path))
    monkeypatch.setattr(transport, "_invoke", invoke)
    for _ in live.NOTICES:
        response = transport("synthetic")
        assert response["usage"]["input_tokens"] == 15
        assert response["usage"]["output_tokens"] == 7
        assert response["choices"][0]["message"]["content"] == "{}"
    assert transport.models == {"provider-model"}
    with pytest.raises(RuntimeError):
        transport("fourth")
    assert len(seen) == 3
    for args, prompt in seen:
        assert args[args.index("--max-turns") + 1] == "1"
        assert args[args.index("--tools") + 1] == ""
        assert "--no-session-persistence" in args and "--strict-mcp-config" in args
        assert args[args.index("--max-budget-usd") + 1] == "0.20"
        assert prompt == "synthetic"


def test_live_probe_fails_closed_on_untrusted_inputs_and_transport_failure(monkeypatch, tmp_path):
    probe = live.SubscriptionTransport(str(tmp_path))
    monkeypatch.setattr(probe, "_invoke", lambda *a: {"is_error": True})
    path = tmp_path / "CC-001.txt"
    path.write_text("Substituted source", encoding="utf-8")
    with pytest.raises(ValueError, match="Unrecognized"):
        live.PinnedExtractor(transport=probe).extract(path, case_id="CC-001")
    with pytest.raises(RuntimeError):
        probe("z" * 12001)
    assert probe.calls == 0
    with pytest.raises(RuntimeError):
        probe("short")
    with pytest.raises(RuntimeError):
        probe("next")
    assert probe.calls == 1


def test_live_probe_disallows_api_credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy")
    probe = live.SubscriptionTransport(str(tmp_path))
    monkeypatch.setattr(probe, "_invoke", lambda *a: pytest.fail("Provider traffic"))
    with pytest.raises(RuntimeError, match="subscription"):
        probe.check_access()


def test_provider_failures_are_scored_and_return_a_nonzero_exit(monkeypatch, tmp_path):
    monkeypatch.setattr(live.SubscriptionTransport, "check_access", lambda self: None)
    monkeypatch.setattr(live.SubscriptionTransport, "_invoke", lambda *a: {"is_error": True})
    monkeypatch.setattr(live, "OUTPUT", tmp_path / "report.json")
    assert live.main() == 1
    report = json.loads(live.OUTPUT.read_text(encoding="utf-8"))
    assert report["run"]["cli_invocations"] == 1
    assert not report["summary"]["regression_gates"]["passed"]
