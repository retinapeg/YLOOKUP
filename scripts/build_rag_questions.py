"""Build the RAG evaluation question set from the synthetic packs' manifests.

Writes ``data/evals/rag_questions.json``. Answerable questions carry the
expected typed answer and every gold location (file + page, optionally with a
string the cited chunk must contain; or file + sheet + cell). Unanswerable
questions carry the terms whose absence from the pack proves there is no answer;
this script asserts that absence and the minimum counts.

Run ``python -m scripts.build_rag_questions`` after regenerating either corpus.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Dict, List

from app.ingestion import ingest_pack, read_txt_pages


ROOT = Path(__file__).resolve().parents[1]
RAG_PACKS = ROOT / "data" / "rag_packs"
LONG_PACKS = ROOT / "data" / "evals" / "long_packs"
OUTPUT = ROOT / "data" / "evals" / "rag_questions.json"
MIN_QUESTIONS, MIN_UNANSWERABLE = 30, 8

TEMPLATES = {
    "commitment": "How much has {investor} committed to the fund in total?",
    "unfunded_commitment": "How much of the investor's commitment is still undrawn?",
    "latest_call_amount": "How much was requested in capital call {call:02d}?",
    "latest_call_due_date": "When is payment for capital call {call:02d} due?",
    "first_call_amount": "What amount was drawn down in the very first capital call?",
    "first_distribution_amount": "How much was paid out in distribution D1?",
    "management_fee_rate": "What annual management fee rate does the fund charge?",
    "current_quarter_fee": "What management fee was charged for {quarter}?",
    "earliest_quarter_fee": "What management fee was charged for {quarter}?",
    "nav": "What was the investor's net asset value at 30 September 2026?",
    "prior_quarter_nav": "What was the NAV at the end of the previous quarter?",
    "tvpi": "What is the fund's TVPI multiple?",
    "net_irr": "What is the net IRR since inception?",
    "largest_holding_fair_value": "What is the fair value of {company}?",
    "smallest_holding_fair_value": "What is the fair value of the holding in {company}?",
}
GENERIC_UNANSWERABLE = (
    ("What carried interest rate does the manager receive?", [r"carried interest", r"\bcarry\b"]),
    ("Who is the fund's auditor?", [r"\bauditor", r"audited by"]),
    ("What is the investor's bank account number?", [r"account number", r"\biban\b", r"sort code"]),
    ("What is the fund's hurdle rate?", [r"hurdle", r"preferred return"]),
    ("When is the next capital call expected?", [r"next (capital )?call", r"expected to call"]),
    ("What is the fund's leverage ratio?", [r"leverage"]),
)
PER_PACK_ANSWERABLE = 8


def _pack_text(paths: List[Path]) -> str:
    return "\n".join(chunk.text for document in ingest_pack(paths) for chunk in document.chunks).casefold()


def _assert_absent(question_id: str, text: str, patterns: List[str]) -> None:
    for pattern in patterns:
        assert not re.search(pattern, text, re.IGNORECASE), f"{question_id}: {pattern!r} is in the pack"


def _money_text(value: str) -> str:
    return f"{Decimal(value):,.2f}"


def _renderings(kind: str, value: str) -> List[str]:
    """Ways the long packs print a value (ISO, UK and long dates; UK and EU amounts)."""
    if kind == "money":
        uk = _money_text(value.lstrip("-"))
        eu = uk.replace(",", "_").replace(".", ",").replace("_", ".")
        return [uk, eu, value.lstrip("-")]
    year, month, day = value.split("-")
    months = ("January February March April May June July August September October November December").split()
    return [value, f"{day}/{month}/{year}", f"{int(day)} {months[int(month) - 1]} {year}"]


def rag_pack_questions() -> List[dict]:
    manifest = json.loads((RAG_PACKS / "manifest.json").read_text(encoding="utf-8"))
    fact_ids = list(TEMPLATES)
    questions: List[dict] = []
    all_companies: Dict[str, set] = {}
    for pack in manifest["packs"]:
        folder = RAG_PACKS / pack["pack"]
        text = _pack_text([folder])
        all_companies[pack["pack"]] = set(re.findall(r"[a-z]+ [a-z]+ ltd", text))

    for number, pack in enumerate(manifest["packs"]):
        folder = RAG_PACKS / pack["pack"]
        rel = str(folder.relative_to(ROOT))
        facts = {fact["id"]: fact for fact in pack["facts"]}
        chosen = [fact_ids[(number * 4 + offset) % len(fact_ids)] for offset in range(PER_PACK_ANSWERABLE)]
        for fact_id in chosen:
            fact = facts[fact_id]
            question = TEMPLATES[fact_id].format(investor=pack["investor"], **fact)
            gold = []
            for location in fact["locations"]:
                entry = dict(location)
                if "page" in entry:
                    entry["contains"] = _money_text(fact["value"]) if fact["kind"] == "money" else fact["value"]
                gold.append(entry)
            answer = {"kind": fact["kind"], "value": fact["value"]}
            if "currency" in fact:
                answer["currency"] = fact["currency"]
            questions.append(dict(id=f"{pack['pack']}:{fact_id}", corpus="rag_packs", pack=pack["pack"],
                                  paths=[rel], question=question, answerable=True, answer=answer, gold=gold))

        text = _pack_text([folder])
        for offset in range(2):
            question, patterns = GENERIC_UNANSWERABLE[(number * 2 + offset) % len(GENERIC_UNANSWERABLE)]
            question_id = f"{pack['pack']}:none-{offset + 1}"
            _assert_absent(question_id, text, patterns)
            questions.append(dict(id=question_id, corpus="rag_packs", pack=pack["pack"], paths=[rel],
                                  question=question, answerable=False, answer=None, gold=[],
                                  absent_patterns=patterns))
        # A company that exists only in another pack: the name is plausible but absent here.
        others = sorted(set().union(*(c for p, c in all_companies.items() if p != pack["pack"]))
                        - all_companies[pack["pack"]])
        company = others[number * 7 % len(others)].title().replace(" Ltd", " Ltd")
        question_id = f"{pack['pack']}:none-other-company"
        patterns = [re.escape(company.casefold())]
        _assert_absent(question_id, text, patterns)
        questions.append(dict(id=question_id, corpus="rag_packs", pack=pack["pack"], paths=[rel],
                              question=f"What is the fair value of {company}?", answerable=False,
                              answer=None, gold=[], absent_patterns=patterns))
    return questions


LONG_TEMPLATES = {
    "capital_call_amount": ("money", "How much capital does the current notice call from the investor?"),
    "due_date": ("date", "By what date must the current capital call be paid?"),
}
LONG_ABSENT = {
    "commitment_amount": ("What is the investor's total commitment to the fund?", [r"commitment amount\s*:"]),
    "due_date": ("By what date must the current capital call be paid?", [r"due date\s*:"]),
}


def long_pack_questions() -> List[dict]:
    manifest = json.loads((LONG_PACKS / "manifest.json").read_text(encoding="utf-8"))
    questions: List[dict] = []
    for pack in manifest["packs"]:
        path = LONG_PACKS / pack["file"]
        rel = str(path.relative_to(ROOT))
        stem = pack["file"].rsplit(".", 1)[0]
        pages = read_txt_pages(path)
        for field, (kind, question) in LONG_TEMPLATES.items():
            gold = pack["gold"].get(field) or {}
            if gold.get("page") is None:
                continue
            value = gold["value"]
            page_text = pages[gold["page"] - 1]
            squashed = " ".join(page_text.split())
            found = [text for text in _renderings(kind, value) if text in squashed]
            assert found, f"{stem}:{field}: {value} not printed on page {gold['page']}"
            location = {"file": pack["file"], "page": gold["page"], "contains": found[0]}
            questions.append(dict(id=f"long-{stem}:{field}", corpus="long_packs", pack=f"long-{stem}", paths=[rel],
                                  question=question, answerable=True, answer={"kind": kind, "value": value},
                                  gold=[location]))
        for field, (question, patterns) in LONG_ABSENT.items():
            if (pack["gold"].get(field) or {}).get("page") is None:
                question_id = f"long-{stem}:none-{field}"
                _assert_absent(question_id, path.read_text(encoding="utf-8"), patterns)
                questions.append(dict(id=question_id, corpus="long_packs", pack=f"long-{stem}", paths=[rel],
                                      question=question, answerable=False, answer=None, gold=[],
                                      absent_patterns=patterns))
    return questions


def main() -> None:
    questions = rag_pack_questions() + long_pack_questions()
    unanswerable = sum(1 for question in questions if not question["answerable"])
    assert len(questions) >= MIN_QUESTIONS, len(questions)
    assert unanswerable >= MIN_UNANSWERABLE, unanswerable
    assert len({question["id"] for question in questions}) == len(questions)
    payload = {
        "notice": "FICTIONAL - SYNTHETIC DATA. Questions over invented documents for software testing.",
        "counts": {"total": len(questions), "answerable": len(questions) - unanswerable,
                   "unanswerable": unanswerable},
        "questions": questions,
    }
    OUTPUT.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(questions)} questions ({unanswerable} unanswerable) to {OUTPUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
