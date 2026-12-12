"""Exercise production comparison paths offline. Never score the held-out split in tests."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal

import pytest

from app.evals import rag
from app.evals.rag_metrics import quality_metrics, score_result, verified_citation
from app.models import ChunkKind, SourceChunk


def _text(page=3, text="Call amount: GBP 175.50"):
    return SourceChunk(
        chunk_id=f"notice:{page}", document_id="a" * 64, source="n.txt", source_type="txt",
        kind=ChunkKind.TEXT, text=text, page=page, char_start=12, char_end=12 + len(text),
    )


def _citation(chunk):
    return {
        "source": chunk.source, "document_id": chunk.document_id, "chunk_id": chunk.chunk_id,
        "quote": chunk.text, "page": chunk.page, "char_start": chunk.char_start, "char_end": chunk.char_end,
    }


def _question():
    return {
        "id": "example", "corpus": "unit", "decoy_pages": [2],
        "answer": {"kind": "money", "value": "175.50", "currency": "GBP"},
        "gold": [{"file": "n.txt", "page": 3, "contains": "175.50"}],
    }


def _score(**changes):
    chunk = _text()
    inputs = {
        "question": _question(), "chunks": [chunk], "mode": "hybrid", "kind": "money",
        "value": Decimal("175.500"), "currency": "GBP", "citation": _citation(chunk),
    }
    return score_result(**(inputs | changes))


@pytest.mark.parametrize("change", [
    {"source": "different.txt"}, {"document_id": "b" * 64}, {"chunk_id": "other:3"},
    {"page": 2}, {"quote": "Invented: GBP 175.50"}, {"quote": "Call amount:"},
    {"char_start": 13, "char_end": 36}, {"char_end": None},
])
def test_correct_scalar_does_not_validate_fabricated_support(change):
    assert _score()["grounded_exact"]
    result = _score(citation=_citation(_text()) | change)
    assert result["exact"] and not result["grounded_exact"]


def test_wrong_chunk_in_context_or_numeric_substring_gets_no_credit():
    assert not _score(chunks=[_text(page=4)])["citation_verified"]
    for literal in ("1175.50", "1,175.50", "175.501"):
        other = _text(text=f"Call amount: GBP {literal}")
        assert not _score(chunks=[other], citation=_citation(other))["citation_verified"]
    # A quote elsewhere on the right page, with no offsets, is also insufficient.
    quote = {"quote": "Call amount:", "char_start": None, "char_end": None}
    assert not _score(citation=_citation(_text()) | quote)["citation_verified"]


def test_typed_exactness_includes_currency_and_units():
    assert _score(currency="USD")["scalar_exact"]
    for bad in ({"currency": "EUR"}, {"currency": None}, {"kind": "percent"},
                {"value": Decimal("175.50001")}, {"value": Decimal("-175.50")},
                {"value": 175.50}, {"value": "175.50"}):
        row = _score(**bad)
        assert row["citation_verified"] and not row["exact"] and not row["grounded_exact"]
    q = _question() | {"answer": {"kind": "date", "value": "2027-01-01"}}
    assert _score(question=q, value=date(2027, 1, 1), kind="date", currency=None)["exact"]
    assert not _score(question=q, value="2027-01-01", kind="date", currency=None)["exact"]


def test_required_gold_cell_and_literal_must_both_match():
    chunk = SourceChunk(
        chunk_id="s", document_id="a" * 64, source="fund.xlsx", source_type="xlsx",
        kind=ChunkKind.SHEET_BLOCK, sheet="Fees", cell_range="B2:C3",
        text="Sheet Fees\nrow | B: Quarter | C: Fee\n2 | Q1 | 10.00\n3 | Q2 | 20.00",
    )
    gold = [{"file": "fund.xlsx", "sheet": "Fees", "cell": "C3"}]
    citation = {
        "source": chunk.source, "document_id": chunk.document_id, "chunk_id": "s",
        "sheet": "Fees", "cell": "C3", "quote": "3 | Q2 | 20.00",
    }
    assert verified_citation(citation, [chunk], gold)
    assert verified_citation(citation | {"quote": "20.00"}, [chunk], gold)
    similar = chunk.model_copy(update={"text": chunk.text.replace("Q2", "120.00")})
    assert not verified_citation(citation | {"quote": "120.00"}, [similar], gold)
    for bad in ({"cell": "C2"}, {"sheet": "Foes"}, {"quote": "2 | Q1 | 10.00"}, {"quote": "3 | Q2"}):
        assert not verified_citation(citation | bad, [chunk], gold)


def test_recall_refusals_citation_and_decoy_use_distinct_denominators():
    active, decoy = _text(), _text(page=2)
    good = _score(chunks=[decoy, active])
    wrong = _score(chunks=[decoy], citation=_citation(decoy))
    refusal = _score(value=None, citation={})
    absent = _question() | {"answer": None, "gold": [], "decoy_pages": []}
    correct_refusal = _score(question=absent, value=None, citation={})
    stats = quality_metrics([good, wrong, refusal, correct_refusal], ranked=True)
    assert wrong["exact"] and not wrong["grounded_exact"]
    assert stats["recall@1"]["numerator"] == 1
    assert stats["recall@3"]["numerator"] == 2
    assert stats["recall@5"]["denominator"] == 3
    assert stats["citation_correct"] == {"numerator": 1, "denominator": 2, "value": 0.5}
    assert stats["abstention"]["value"] == 1
    assert stats["false_abstention"]["value"] == 1 / 3
    assert stats["decoy_at_1"]["value"] == 2 / 3
    assert stats["decoy_answer"]["value"] == stats["decoy_resistance"]["value"] == 1 / 3
    assert quality_metrics([correct_refusal], ranked=False)["recall@5"]["value"] is None
    assert quality_metrics([correct_refusal], ranked=True)["citation_correct"]["value"] is None


def test_decoy_file_with_the_same_value_cannot_supply_evidence():
    decoy = _text().model_copy(update={"source": "prior.txt", "document_id": "b" * 64})
    item = _score(question=_question() | {"decoy_files": ["prior.txt"]},
                  chunks=[decoy], citation=_citation(decoy))
    assert item["exact"] and item["cited_decoy"] and not item["citation_verified"]
    assert item["first_covering_rank"] is None


def test_heldout_manifest_and_every_source_verified_before_use(monkeypatch, tmp_path):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"Synthetic text")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "version": 1, "sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest()},
        "questions": [{"paths": [path.name]}],
    }))
    monkeypatch.setattr(rag, "HELDOUT", manifest)
    monkeypatch.setattr(rag, "ROOT", tmp_path)
    monkeypatch.setattr(rag, "HELDOUT_SHA256", hashlib.sha256(manifest.read_bytes()).hexdigest())
    assert rag._heldout_questions() == [{"paths": [path.name]}]
    path.write_bytes(b"Substitution")
    with pytest.raises(ValueError, match="hash mismatch for sample.txt"):
        rag._heldout_questions()
    manifest.write_text("{}")
    with pytest.raises(ValueError, match="hash mismatch for manifest.json"):
        rag._heldout_questions()


def test_comparison_runs_real_pipeline_without_network_or_heldout(tmp_path, monkeypatch, capsys):
    def unexpected(*args, **kwargs):
        raise AssertionError("offline development evaluation tried to call a provider or use hold-out data")

    monkeypatch.setattr(rag, "_heldout_questions", unexpected)
    monkeypatch.setattr("socket.socket.connect", unexpected)
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    output = tmp_path / "reports" / "comparison.json"
    assert rag.main(["compare", "--embedder", "hashing", "--index-root", str(tmp_path / "idx"),
                     "--output", str(output)]) == 0
    assert "non-semantic test double" in capsys.readouterr().out
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["synthetic"] and "heldout" not in report
    assert report["pack_open_latency"]["count"] == 16
    assert len(report["manifest_sha256"]) == 4
    assert len(report["qa"]["rows"]) == 69 * 4
    assert len(report["extraction"]["rows"]) == 120 * 4
    assert report["extraction"]["summary"]["full"]["all"]["exact"]["numerator"] == 120
    for mode in ("full", "bm25", "dense", "hybrid"):
        qa = report["qa"]["summary"][mode]["all"]
        fields = report["extraction"]["summary"][mode]["all"]
        assert qa["count"] == qa["latency"]["count"] == 69
        assert qa["abstention"]["denominator"] == 14
        assert qa["numeric_exact"]["denominator"] == 42
        assert fields["count"] == 120 and fields["latency"]["count"] == 12
        assert fields["abstention"]["denominator"] == 12
        assert fields["numeric_exact"]["denominator"] == 25
        assert fields["decoy_answer"]["denominator"] == 60
        assert fields["decoy_answer"]["numerator"] == 0
        assert qa["context_bytes"]["mean"] > qa["context_words"]["mean"] > 0
        assert len(report["extraction"]["by_field"][mode]) == 10
        if mode in ("full", "bm25"):
            assert qa["grounded_answer"]["numerator"] == 55
            assert qa["citation_correct"]["numerator"] == 55
            assert qa["abstention"]["numerator"] == 14
            assert fields["grounded_answer"]["numerator"] == 108
            assert fields["numeric_exact"]["numerator"] == 25
        if mode != "full":
            assert qa["recall@5"]["denominator"] == 55
            assert fields["recall@5"]["denominator"] == 108
            assert fields["guard_words"]["total"] > 0
        else:
            assert qa["recall@5"]["value"] is None and fields["guard_words"]["total"] == 0


def test_tamper_stops_before_replacing_report(tmp_path, monkeypatch):
    report = tmp_path / "result.json"
    report.write_bytes(b"previous run")
    monkeypatch.setitem(rag.FROZEN, rag.DEFAULT_QUESTIONS, "f" * 64)
    assert rag.main(["compare", "--output", str(report)]) == 2
    assert report.read_bytes() == b"previous run"


def test_bm25_only_never_initializes_an_embedding_backend(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("BM25 attempted to initialize a provider")

    monkeypatch.setattr(rag, "make_embedder", unexpected)
    output = tmp_path / "sparse.json"
    assert rag.main(["retrieval", "--modes", "bm25", "--embedder", "openai", "--output", str(output)]) == 0
    report = json.loads(output.read_bytes())
    assert report["summary"]["bm25"]["all"]["questions"] == 55
    assert report["embedder"] == "none (BM25 only)"


def test_synthetic_gates_detect_each_failure_and_reject_no_support():
    from copy import deepcopy
    from app.evals.rag_metrics import regression_failures

    metrics = {
        "abstention": {"numerator": 2, "denominator": 2},
        "citation_correct": {"numerator": 8, "denominator": 8},
        "decoy_answer": {"numerator": 0, "denominator": 3},
        "grounded_answer": {"value": 1.0},
    }
    report = {
        task: {"summary": {mode: {"all": deepcopy(metrics)} for mode in rag.MODES}}
        for task in ("extraction", "qa", "heldout")
    }
    assert not regression_failures(report)
    dense = report["extraction"]["summary"]["dense"]["all"]
    dense["grounded_answer"]["value"] = .36
    assert not regression_failures(report)
    dense["grounded_answer"]["value"] = .34
    report["qa"]["summary"]["bm25"]["all"]["decoy_answer"]["numerator"] = 1
    report["heldout"]["summary"]["hybrid"]["all"]["citation_correct"]["numerator"] = 7
    report["heldout"]["summary"]["full"]["all"]["abstention"] = {"numerator": 0, "denominator": 0}
    failures = regression_failures(report)
    assert len(failures) == 4
    assert {failure.split()[0] for failure in failures} == {
        "extraction/dense", "qa/bm25", "heldout/hybrid", "heldout/full",
    }


def test_test_doubles_cannot_pass_the_live_embedding_gate(tmp_path):
    with pytest.raises(SystemExit) as caught:
        rag.main(["compare", "--embedder", "hashing", "--index-root", str(tmp_path), "--fail-on-regression"])
    assert caught.value.code == 2
    assert not list(tmp_path.iterdir())


def test_historical_replay_rejects_unverified_code(monkeypatch, tmp_path):
    from scripts import replay_handover

    monkeypatch.setattr(replay_handover.subprocess, "check_output", lambda *a, **kw: b"# altered")
    with pytest.raises(ValueError, match="digest"):
        with replay_handover.original_extractor(tmp_path):
            pytest.fail("unverified module loaded")
