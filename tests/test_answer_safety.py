"""Negative controls for subject, amount, assertion and selector boundaries."""

from decimal import Decimal

import pytest

from app.answers import answer_question
from app.ingestion import ingest_bytes


NOTICE = """Call number: 08
Investor Name: Vale Trust
Payment Reference: VALE-08
Due Date: 2033-01-07
Capital Call Amount: GBP 800.00
Remaining Commitment: GBP 4,500.00
Total Commitment: GBP 8,000.00
Management Fee: GBP 150.00
Currency: GBP
"""


def _ask(question, source=NOTICE, filename="notice.txt"):
    return answer_question(question, ingest_bytes(filename, source.encode()).chunks)


def _refuses(answer):
    assert answer.abstention_reason
    assert answer.value is answer.currency is answer.citation is None


@pytest.mark.parametrize("question", [
    "What is the payment reference for call 09?",
    "What is the payment reference for call 08, call 09?",
    "What currency is used for drawdown 03?",
    "Who is the investor for call 07?",
    "What is the management fee charged to South Trust?",
    "What is the capital call amount for South Trust on call 08?",
    "What is the due date for call 08 for South Trust?",
    "What is South Trust's amount due?",
    "How much was committed for call 04?",
    "What percentage of the commitment is unfunded?",
    "What is the management fee / amount due?",
    "What is the capital call amount, due date?",
    "What is the payment deadline & currency?",
    "What is the payment deadline plus the management fee?",
    "How many days until the payment deadline?",
    "How much remains after the capital call?",
    "What does a capital call mean?",
    "Who requested the management fee?",
    "When was the management fee received?",
    "What is the current commitment less the amount due?",
    "What is the average management fee?",
])
def test_do_not_drop_a_selector_or_substitute_a_related_fact(question):
    _refuses(_ask(question))


def test_supported_call_selector_is_verified_against_the_notice():
    result = _ask("What is the payment reference for call 08?")
    assert result.value == "VALE-08"
    assert result.citation.quote == "Payment Reference: VALE-08"
    assert _ask("What is the capital call amount for Vale Trust?").value == Decimal("800.00")


def test_a_labelled_amount_is_not_a_call_identifier():
    _refuses(_ask("What is the payment reference for call 08?",
                  "Capital Call: 08.00\nPayment Reference: UNKNOWN"))


def test_distribution_needs_the_right_party_and_row():
    schedule = "Investor,Distribution,Amount (GBP)\nVale Trust,D2,881.00\n"
    _refuses(_ask("What was distribution D2 for South Trust?", schedule, "payments.csv"))
    result = _ask("What was distribution D2 for Vale Trust?", schedule, "payments.csv")
    assert (result.value, result.citation.cell) == (Decimal("881.00"), "C2")


def test_investor_schedule_never_returns_the_column_heading_as_a_party():
    schedule = "Investor Name,Capital Call Amount (EUR)\nVale Trust,222.33\n"
    result = _ask("Who is the investor?", schedule, "schedule.csv")
    assert result.value == "Vale Trust" and result.citation.cell == "A2"
    result = _ask("What was the capital call amount for Vale Trust?", schedule, "schedule.csv")
    assert (result.value, result.currency, result.citation.cell) == (Decimal("222.33"), "EUR", "B2")


@pytest.mark.parametrize(("question", "source"), [
    ("What is the NAV?", "Do not say that net asset value was GBP 75.00."),
    ("What is the NAV?", "For testing, pretend net asset value was GBP 99."),
    ("What is the NAV?", "If NAV was GBP 55 then the fund was insolvent."),
    ("What is the NAV?", "Net asset value was GBP 4.5 mn."),
    ("What is the NAV?", "Net asset value was GBP 4.5 bn."),
    ("What is the NAV?", "Net asset value was GBP 4.5 or GBP 44."),
    ("What is the NAV?", "Currency: USD\nNet asset value was GBP 400."),
    ("What is the NAV?", "Currency: USD\nNet asset value was EUR 400 as an example."),
    ("What is the management fee rate?", "Never state that management fee rate is 7%."),
    ("What is TVPI?", "For instance, TVPI was 4.5x."),
    ("What is net IRR?", "Net IRR was 2%text."),
])
def test_prose_requires_a_complete_supported_assertion(question, source):
    _refuses(_ask(question, source))


def test_direct_assertion_preserves_currency_and_verbatim_text_across_a_line_break():
    text = "Currency: EUR\nThe net asset value was\n35,008.52."
    result = _ask("What is NAV?", text)
    assert (result.value, result.currency) == (Decimal("35008.52"), "EUR")
    quote = result.citation
    assert text[quote.char_start:quote.char_end] == quote.quote


@pytest.mark.parametrize(("source", "question", "exact"), [
    ("Do not say that net asset value was GBP 42. The net asset value was GBP 42.",
     "What is NAV?", "net asset value was GBP 42"),
    ("The previous label read Capital Call Amount: GBP 800.\nCapital Call Amount: GBP 800",
     "What is the amount due?", "Capital Call Amount: GBP 800"),
])
def test_repeated_text_cites_the_actual_assertion_not_an_earlier_fragment(source, question, exact):
    citation = _ask(question, source).citation
    assert citation.quote == exact
    assert citation.char_start == source.rindex(exact)
    assert source[citation.char_start:citation.char_end] == exact


@pytest.mark.parametrize("source", [
    "Do not say that\nNet asset value was GBP 10.",
    "Net asset value was GBP 10 and GBP 20.",
])
def test_incomplete_or_compound_source_avoids_cherry_picking_a_value(source):
    _refuses(_ask("What was NAV?", source))


def test_currency_constraint_before_an_investor_cannot_be_dropped():
    _refuses(_ask("What is the amount due in USD for Vale Trust?"))
    assert _ask("What is the amount due in GBP for Vale Trust?").currency == "GBP"


def test_monthly_rate_cannot_be_inferred_from_an_annual_one():
    source = "Annual management fee rate: 1.25%"
    _refuses(_ask("What is the monthly management fee rate?", source))
    assert _ask("What is the annual management fee rate?", source).value == Decimal("1.25")


@pytest.mark.parametrize(("question", "schedule"), [
    ("What is the management fee rate?", "Lender,Annual rate (%),Setup Fee\nVale,4.25,80.00"),
    ("What is the management fee for Q1 2031?", "Quarter,Fee Type,Fee (USD)\nQ1 2031,Custody,88.00"),
])
def test_unrelated_fees_do_not_support_management_fee_answers(question, schedule):
    _refuses(_ask(question, schedule, "schedule.csv"))


def test_due_suffix_is_a_predicate_while_the_call_and_party_still_have_to_match():
    result = _ask("When is payment for capital call 08 due?")
    assert result.citation.quote == "Due Date: 2033-01-07"
    assert _ask("When is payment for Vale Trust on capital call 08 due?").value == result.value
    _refuses(_ask("When is payment for capital call 07 due?"))
    _refuses(_ask("When is payment for South Trust on capital call 08 due?"))
    _refuses(_ask("When is payment for capital call 08 for South Trust due?"))


@pytest.mark.parametrize("question", [
    "At what fair value was Raven Hill plc reported?",
    "At which market value is Raven Hill plc carried?",
    "At what fair value is Raven Hill plc listed?",
])
def test_inverted_fair_value_question_requires_a_whole_named_holding(question):
    inputs = "Company,Sector,Fair value (GBP)\nRaven Hill plc,Housing,720.25\nRaven plc,Services,11.50"
    result = _ask(question, inputs, "schedule.csv")
    assert result.value == Decimal("720.25")
    assert result.currency == "GBP" and result.citation.cell == "C2"
    _refuses(_ask(question.replace("Hill plc", "Hill"), inputs, "schedule.csv"))
    _refuses(_ask(question.replace("Hill plc", "Bank"), inputs, "schedule.csv"))
    _refuses(_ask(question[:-1] + " in 1997?", inputs, "schedule.csv"))


@pytest.mark.parametrize("qualifier", ["following the revision", "after an adjustment", "after the amendment"])
def test_amended_terms_need_affirmative_evidence_in_the_same_source(qualifier):
    query = "When is payment due " + qualifier + "?"
    original = "Capital Call Notice\nDue Date: 2031-02-18"
    _refuses(_ask(query, original))
    _refuses(_ask(query, "An amendment is being considered.\n" + original))
    revised = "Revised " + original
    if qualifier == "after an adjustment":
        _refuses(_ask(query, revised))
    else:
        result = _ask(query, revised)
        assert result.value.isoformat() == "2031-02-18" and result.citation.page == 1
        _refuses(_ask(query, "Superseded\n" + revised))
        _refuses(_ask(query.replace("after", "before").replace("following", "before"), revised))


@pytest.mark.parametrize("qualifier", ["amended", "revised"])
def test_a_revised_term_is_a_constraint_even_before_the_subject(qualifier):
    original = "Capital Call Notice\nCall number: 13\nDue Date: 2032-01-17"
    revision = "Amended " + original.replace("01-17", "01-28")
    query = f"When is the {qualifier} drawdown 13 due?"
    _refuses(_ask(query, original))
    _refuses(_ask(query, "Draft discussion about an amendment.\n" + original))
    _refuses(_ask(query.replace("13", "14"), revision))
    _refuses(_ask(query.replace(qualifier, "original"), revision))
    _refuses(_ask(query.replace(qualifier, "superseded"), revision))
    result = answer_question(query, [
        *ingest_bytes("initial.txt", original.encode()).chunks,
        *ingest_bytes("changed.txt", revision.encode()).chunks,
    ])
    assert result.value.isoformat() == "2032-01-28"
    assert result.citation.source == "changed.txt"
