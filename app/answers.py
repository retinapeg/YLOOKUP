"""Extract one literal financial fact from a supplied evidence set.

This is a deliberately bounded reader. The caller chooses the chunks, which
may be a whole pack or just the top retrieval hits. No file access, model
call, control, calculation or approval is available to a question or source.
An unknown question, missing selector or disagreement yields an abstention.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, Inexact, localcontext
from typing import Iterator, Sequence

from app.extraction import NOTICE_PATTERNS, parse_date, statement_literal
from app.ingestion import cell_in_range, contains_untrusted_instruction, is_archived_page
from app.models import AnswerCitation, ChunkKind, GroundedAnswer, SourceChunk
from app.normalization import normalize_currency_code, normalize_monetary_value

_DATE = r"\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4}|\d{1,2}\s+[a-z]+\s+\d{4}"
_QUARTER = r"q[1-4]\s+\d{4}"
_CALL = r"\b(?:call|drawdown)\s*(?:(?:no\.?|number|#)\s*:?\s*)?0*(\d{1,6})\b(?![.,]\d)"
_DISTRIBUTION = r"\bdistribution\s*#?\s*(d?\d+)\b"


def _key(text: str) -> str:
    return " ".join(text.casefold().replace("_", " ").replace("’", "'").split())


@dataclass(frozen=True)
class _Question:
    field: str
    entry: str = ""       # explicitly numbered call or distribution
    quarter: str = ""
    entity: str = ""
    as_of: date | None = None
    revised: bool = False


def _named_investor(q: str) -> str:
    """A named party must match evidence even when there is also a call number."""
    for pattern in (
        r"\b(?:has|did) (.+?) (?:committed|commit)\b",
        r"^(?:what(?:'s| is| was) |when is |how much (?:is|was|of) )?(.+?)'s "
        r"(?:total |remaining |unfunded )?(?:commitment|capital call|call amount|amount due|"
        r"payment|management fee|due date|call date|nav)\b",
        r"\b(?:for|commitment of|charged to|owed by|payable by|requested from) (.+)$",
    ):
        match = re.search(pattern, q)
        if not match:
            continue
        party = match[1]
        # "When is payment for <party or call> due?" closes the predicate
        # after the selector. Check a named party and a call independently.
        if re.search(r"\bwhen\b.*\bpayment\b", q):
            party = party.removesuffix(" due")
        party = re.sub(rf" (?:on|for|under) (?:the )?(?:capital )?{_CALL}$", "", party)
        party = re.sub(rf"^(?:the )?(?:capital )?{_CALL} for ", "", party)
        if re.fullmatch(
            rf"(?:the |this |current |the current )?(?:first )?(?:capital )?"
            rf"(?:{_CALL}|{_DISTRIBUTION}|{_QUARTER}|call(?: notice)?|drawdown|notice|"
            rf"investor|limited partner|fund|document|(?:last |previous |prior )?quarter)", party,
        ):
            continue
        return party
    return ""


# Preserve the actual subject even when the query contains multiple recognized
# terms. A date cannot answer an amount question, or a commitment a percentage.
_SUBJECTS = {
    r"amount due|call amount|amount requested": {"capital_call_amount"},
    r"commitment|committed|commit": {"commitment_amount", "unfunded"},
    r"management fees?": {"management_fee", "fee_rate"},
    r"payment deadline|due date|date due": {"due_date"},
    r"call date|notice date": {"call_date"},
    r"(?:account|bank|wire|payment) reference": {"bank_account_reference"},
    r"currency": {"currency"},
    r"investor name": {"investor_name"},
    r"fund name": {"fund_name"},
    r"nav|net asset value": {"nav", "prior_nav"},
    r"tvpi|total value to paid.in": {"tvpi"},
    r"irr|internal rate of return": {"irr"},
    r"fair value|market value": {"fair_value"},
    r"distribution": {"distribution"},
    r"when|date": {"due_date", "call_date"},
    r"who": {"investor_name", "fund_name"},
    r"percent(?:age)?|rate|ratio": {"fee_rate", "irr", "tvpi"},
}


def _question(question: str) -> _Question | None:
    """Resolve a single subject without dropping row, party or period constraints."""
    if len(question) > 500:
        return None
    q = _key(question).strip(" ?.").replace("capital-call", "capital call")
    if not q or contains_untrusted_instruction(q):
        return None
    # A request for a revised term needs affirmative amendment evidence.
    # Never interpret a date cutoff or an arithmetic adjustment as a revision.
    clean = re.sub(
        r" (?:after|following) (?:the )?(?:amendment|revision)$", "", q,
    )
    # Accept an adjective on the requested term, never inside a party name.
    clean = re.sub(
        r"^((?:what(?:'s| is| was)|when (?:is|was)|how much (?:is|was)) (?:the )?)"
        r"(?:amended|revised) (?=(?:capital call|drawdown|payment|due date|amount due|call date)\b)",
        r"\1", clean,
    )
    revised = clean != q
    if re.search(
        r"\b(?:amendment|revision|amended|revised|unamended|original|draft|withdrawn|"
        r"superseded|archived|unrevised)\b", clean,
    ):
        return None
    q = clean
    subject = _subject(q)
    if not subject:
        return None
    if revised:
        subject = replace(subject, revised=True)
    # Strip only the identifiers we will actually verify in the source.
    remaining = q.replace(subject.entity, "", 1) if subject.entity else q
    if subject.entry:
        selector = _DISTRIBUTION if subject.field == "distribution" else _CALL
        remaining = re.sub(selector, "", remaining, count=1)
    if subject.as_of:
        remaining = re.sub(_DATE, "", remaining, count=1)
    if subject.quarter:
        remaining = remaining.replace(subject.quarter, "", 1)
    if re.search(r"\d", remaining) or ("%" in remaining and subject.field not in {"fee_rate", "irr"}):
        return None
    if any(re.search(rf"\b(?:{term})\b", remaining) and subject.field not in allowed
           for term, allowed in _SUBJECTS.items()):
        return None
    return subject


def _subject(q: str) -> _Question | None:
    if re.search(
        r"^(?:is|are|can|will|has|does|did|do|was|were)\b|\b(?:and|or|approval|approv(?:e|ed)|"
        r"reject(?:ed)?|authori[sz]e(?:d)?|should|calculate|sum|difference|"
        r"variance|reconcile|change|increase|decrease|forecast|next|future|expected|"
        r"compare|match|mismatch|override|ignore|gross|projected|estimate|convert|"
        r"average|plus|minus|versus|vs|along with|as well as|after|before|why|where|"
        r"monthly|daily|weekly|biweekly|fortnightly|semiannual|semi-annual|"
        r"how many|how long|days until|explain|define|mean|purpose|status)\b|[;?&+]", q
    ):
        return None
    if re.search(r"\b(?:fair value|market value)\b", q):
        company = re.search(r"\b(?:of|for) (?:the holding in )?(.+)$", q)
        if company is None:
            # Inverted questions put the holding between the measure and
            # the reporting verb. Keep the whole entity for the row match.
            company = re.fullmatch(
                r"at (?:what|which) (?:fair|market) value (?:is|was) (.+?) "
                r"(?:recorded|reported|carried|shown|listed)", q,
            )
        return _Question("fair_value", entity=company[1]) if company else None

    entity = _named_investor(q)
    call = re.search(_CALL, q)
    first = bool(re.search(r"\bfirst\b", q))
    if (first and call) or re.search(r"\b(?:second|third|fourth|fifth)\b", q):
        return None
    entry = call[1] if call else "1" if first else ""
    period = re.search(rf"\b({_QUARTER})\b", q)
    dated = re.search(rf"\b({_DATE})\b", q)
    if entry and re.search(r"\b(?:nav|net asset value|management fees?|tvpi|irr|distribution|"
                           r"commitment|committed|unfunded|uncalled|undrawn)\b", q):
        return None
    if re.search(r"\b(?:nav|net asset value)\b", q):
        if period:
            return None
        if re.search(r"\b(?:last|previous|prior) quarter\b", q):
            return None if dated else _Question("prior_nav", entity=entity)
        if re.search(r"\b(?:prior|previous|last|historical)\b", q):
            return None
        if dated:
            return _Question("nav", as_of=parse_date(dated[1]), entity=entity)
        return None if re.search(r"\d", q) else _Question("nav", entity=entity)
    if dated or re.search(r"\b(?:last|prior|previous|historical)\b", q):
        return None
    if re.search(r"\bmanagement fees?\b", q) or re.fullmatch(r"(?:what is the )?fee(?: rate)?", q):
        if re.search(r"\b(?:performance|carried|transaction|basis|days|date|when)\b", q):
            return None
        field = "fee_rate" if re.search(r"\b(?:rate|percent(?:age)?)\b|%", q) else "management_fee"
        if not period and re.search(r"\d", q):
            return None
        return _Question(field, quarter=period[1] if period else "", entity=entity)
    if period or re.search(r"\b\d{4}\b", q.removesuffix(entity)):
        return None
    if re.search(r"\b(?:tvpi|total value to paid.in)\b", q):
        return _Question("tvpi", entity=entity)
    if re.search(r"\b(?:irr|internal rate of return)\b", q):
        return _Question("irr", entity=entity)

    if re.search(r"\b(?:unfunded|undrawn|uncalled|remaining commitment)\b", q):
        return _Question("unfunded", entity=entity)
    if re.search(r"\b(?:percent(?:age)?|rate|ratio)\b|%", q):
        return None
    if re.search(r"\b(?:commitment|committed|commit)\b", q):
        return _Question("commitment_amount", entity=entity)
    if re.search(r"\bdistribution\b", q):
        item = re.search(_DISTRIBUTION, q)
        if not item or re.search(r"\b(?:date|when)\b", q):
            return None
        return _Question("distribution", entry=item[1], entity=entity)
    if re.search(r"\bcurrency\b", q):
        return _Question("currency", entry=entry, entity=entity)
    if re.search(r"\b(?:bank|account|payment|wire) reference\b", q):
        return _Question("bank_account_reference", entry=entry, entity=entity)
    if re.search(r"\bdocument type\b", q):
        return _Question("document_type", entry=entry, entity=entity)
    if re.search(r"\b(?:investor name|who is the (?:investor|limited partner)|investor's name)\b", q):
        return _Question("investor_name", entry=entry, entity=entity)
    if re.search(r"\b(?:fund name|name of the fund|fund's name|which fund)\b", q):
        return _Question("fund_name", entry=entry, entity=entity)

    if re.search(r"\b(?:was|were|has|had)\b.*\bpaid\b|\b(?:settled|received)\b", q):
        return None
    if re.search(r"\b(?:due date|payment deadline|payment due|date due)\b", q) or (
        re.search(r"\b(?:when|date)\b", q) and re.search(r"\b(?:paid|pay|due|payment)\b", q)
    ):
        field = "due_date"
    elif re.search(r"\b(?:call date|notice date|date of (?:the )?(?:capital )?call|when .+(?:call|notice) issued)\b", q):
        field = "call_date"
    elif re.search(
        r"\b(?:amount due|total due|call amount|capital call|drawdown|capital .+ call|"
        r"how much .+ (?:due|called)|amount (?:requested|called))\b", q
    ):
        if re.search(r"\b(?:why|where|when|date|purpose|address|number|status|account|details|who)\b", q):
            return None
        field = "capital_call_amount"
    else:
        return None
    return _Question(field, entry=entry, entity=entity)


@dataclass(frozen=True)
class _Literal:
    value: str
    quote: str
    cell: str | None = None
    currency: str | None = None
    percent_column: bool = False
    offset: int | None = None


# A subject is always bound to a local, complete literal. In particular the
# two values in a comparative NAV sentence have separate subjects.
_MONEY = (
    r"\(?(?:(?-i:[A-Z]{3})\s+|[£€$]\s*)?[-+]?\d(?:[\d,.]*\d)?\)?(?=[.,]?(?:\s|$))"
    r"(?!\s*(?:[\d%]|(?:[kmb]|thousand|million|billion)\b))"
)
_NAV = rf"\b(?:net asset value|nav)(?:\s+(?:at|as of)\s+(?P<date>{_DATE}))?\s+(?:was|is)\s+"
_PROSE = {
    "commitment_amount": rf"\btotal commitment(?:\s+to the fund)?\s+(?:is|was)\s+(?P<value>{_MONEY})",
    "unfunded": rf"\b(?:unfunded|undrawn|uncalled) commitment\s+(?:is|was)\s+(?P<value>{_MONEY})",
    "nav": _NAV + rf"(?P<value>{_MONEY})",
    "prior_nav": _NAV + rf"{_MONEY},?\s+compared (?:with|to)\s+(?P<value>{_MONEY})"
                          r"\s+at the\s+end of the (?:previous|prior) quarter",
    "tvpi": r"\btvpi\)?\s+(?:was|is)\s+(?P<value>\d+(?:\.\d+)?[x×])",
    "irr": r"\bnet irr(?: since inception)?\s+(?:was|is)\s+(?P<value>[+-]?\d+(?:\.\d+)?%)",
    "fee_rate": r"\bmanagement fee(?: rate)?\s+(?:is|was)\s+(?:charged at )?(?P<value>\d+(?:\.\d+)?%)",
    "management_fee": rf"\b(?P<quarter>{_QUARTER})\s+(?:management )?fee(?: charged to the investor)?"
                      rf"\s+(?:was|is)\s+(?P<value>{_MONEY})",
}
_EXTRA_LABELS = {
    "unfunded": {"unfunded commitment", "remaining commitment", "remaining commitment amount",
                 "uncalled commitment", "undrawn commitment"},
    "nav": {"nav", "net asset value"},
    "prior_nav": {"prior quarter nav", "previous quarter nav"},
    "tvpi": {"tvpi"},
    "irr": {"net irr"},
    "fee_rate": {"management fee rate", "annual management fee rate"},
    "fair_value": {"fair value", "market value"},
    "distribution": {"distribution amount"},
}


def _matches_label(q: _Question, label: str, value: str) -> bool:
    if q.field == "nav":
        dated = re.fullmatch(rf"(?:nav|net asset value) (?:at|as of) ({_DATE})", label)
        if dated:
            return q.as_of is None or parse_date(dated[1]) == q.as_of
        if q.as_of:
            return False
    return label in _EXTRA_LABELS.get(q.field, ()) or any(
        pattern.fullmatch(f"{label}: {value}") for pattern in NOTICE_PATTERNS.get(q.field, ())
    )


_PROSE_INTRO = re.compile(
    r"(?:(?:the|your|our|its)\b\s*)?(?:(?:fund|investor|partnership)'s\b\s*)?(?:annual|current)?"
    r"|total value to paid.in(?: capital)? \("
)
_PROSE_END = re.compile(
    r"\s*\Z|[ \t]*[.;](?=\s|\Z)|,?\s+(?:compared\s+(?:with|to)\b|"
    r"(?:and|while)\s+(?:the\s+)?(?:net\s+irr|tvpi|net\s+asset\s+value|nav|"
    r"unfunded\s+commitment|management\s+fee)\b)", re.I
)


def _direct_assertion(field: str, match: re.Match[str]) -> bool:
    """Reject fragments of quotations, instructions, hypotheticals and scaled values."""
    text = match.string
    # A keyword inside "do not say that NAV was ..." is not a financial subject.
    before = text[max(0, match.start() - 200):match.start()]
    if re.search(r"\b(?:that|quote|say|pretend|assume|example|hypothetical)\s*[:,]?\s*\n\s*$", before, re.I):
        return False
    intro = _key(re.split(r"\n|(?<=[.!?;])\s+", before)[-1])
    if not _PROSE_INTRO.fullmatch(intro) and not re.search(r"[\d%x×],? (?:and|while)(?: the)?$", intro):
        return False
    # Do not silently turn a scaled amount such as "GBP 2.5 bn" into GBP 2.5.
    if _PROSE_END.match(text, match.end()):
        return True
    return field == "fee_rate" and bool(re.match(r"^\s+(?:of|on|per annum|annually)\b",
                                                  text[match.end():match.end() + 100], re.I))


def _page_values(q: _Question, chunk: SourceChunk) -> Iterator[_Literal]:
    if q.entry and set(re.findall(_CALL, _key(chunk.text))) != {q.entry}:
        return
    lines = chunk.text.splitlines()
    if q.entity:
        # A passing mention of the party elsewhere on the page is insufficient.
        parties = {
            _key(m["value"])
            for line in lines for pattern in NOTICE_PATTERNS["investor_name"]
            if (m := pattern.fullmatch(line))
        }
        parties.update(re.findall(r"\bprepared for ([^.()]+?) \((?:the )?investor\)", _key(chunk.text)))
        if parties != {q.entity} or q.field == "fair_value":
            return
    currencies = {
        _key(m["value"])
        for line in lines for pattern in NOTICE_PATTERNS["currency"]
        if (m := pattern.fullmatch(line))
    }
    if not q.quarter:
        cursor = 0
        for line in lines:
            start = chunk.text.index(line, cursor)
            cursor = start + len(line)
            label, sep, raw = line.partition(":")
            literal = raw if sep and _matches_label(q, _key(label), raw) else statement_literal(q.field, line)
            if literal is not None:
                if len(currencies) > 1:
                    raise ValueError("Conflicting currencies")
                yield _Literal(literal.strip(), line.strip(), currency=next(iter(currencies), None),
                               offset=start + len(line) - len(line.lstrip()))
    if q.field in _PROSE:
        # Layout extraction can wrap phrases onto the next line. Match across
        # whitespace without changing the quotation or the page offsets.
        pattern = _PROSE[q.field].replace(" ", r"\s+")
        for match in re.finditer(pattern, chunk.text, re.I):
            if q.as_of and (not match["date"] or parse_date(match["date"]) != q.as_of):
                continue
            if q.quarter and _key(match.groupdict().get("quarter", "")) != q.quarter:
                continue
            if not _direct_assertion(q.field, match):
                continue
            if len(currencies) > 1:
                raise ValueError("Conflicting currencies")
            yield _Literal(match["value"], match[0], currency=next(iter(currencies), None),
                           offset=match.start())


def _table_rows(chunk: SourceChunk) -> Iterator[tuple[list[str], list[str], list[str | None], str]]:
    """Preserve blank cells and original column addresses for sheet citations."""
    if chunk.kind is ChunkKind.TEXT:
        return
    lines = [line for line in chunk.text.splitlines() if line.strip()]
    if chunk.sheet:
        if len(lines) < 3:
            return
        columns = [re.fullmatch(r"([A-Z]+)(?:: (.*))?", part) for part in lines[1].split(" | ")[1:]]
        if not columns or not all(columns):
            return
        headers = [m[2] or "" for m in columns]
        for line in lines[2:]:
            number, *values = line.split(" | ")
            if len(values) != len(headers) or not re.fullmatch(r"[1-9]\d*", number):
                continue
            cells = [m[1] + number for m in columns]
            if all(cell_in_range(cell, chunk.cell_range) for cell in cells):
                yield headers, values, cells, line
    elif chunk.kind == ChunkKind.TABLE:
        headers = []
        for line in lines:
            values = re.split(r"(?: {2,}|\t|\s*\|\s*)", line.strip())
            if len(values) < 2:
                continue
            if not headers:
                if len(values) != 2:
                    headers = values
                    continue
                # Page tables can be vertical label/value pairs just like
                # sheet summaries. Keep the first pair in the evidence.
                headers = ["", ""]
            if len(headers) == len(values):
                yield headers, values, [None] * len(values), line


def _table_values(q: _Question, chunk: SourceChunk) -> Iterator[_Literal]:
    rows = list(_table_rows(chunk))
    if not rows:
        return
    # An explicit item/measure pair can head a narrow schedule. Otherwise
    # two-column summaries have labels down the left and no header row.
    if rows[0][0] == ["", ""]:
        first = rows[0][1]
        investor_labels = {"investor", "investor name", "limited partner"}
        # A minimal two-column investor schedule can otherwise produce the
        # second column's heading as the investor name.
        second = _key(re.sub(r"\s*\([A-Z]{3}\)$", "", first[1]))
        investor_schedule = _key(first[0]) in investor_labels and any(
            _matches_label(_Question(name), second, "value")
            for name in (*NOTICE_PATTERNS, *_EXTRA_LABELS)
        )
        if investor_schedule or _key(first[0]) in {"call", "distribution", "company", "holding", "quarter"}:
            rows = [(first, values, cells, quote) for _, values, cells, quote in rows[1:]]
        else:
            pairs = [(_key(v[0]).rstrip(":"), v[1], cells[1], quote) for _, v, cells, quote in rows]
            parties = {_key(value) for label, value, _, _ in pairs if label in investor_labels}
            currencies = {_key(value) for label, value, _, _ in pairs if label == "currency"}
            if q.entry or q.quarter or (q.entity and parties != {q.entity}):
                return
            for label, value, cell, quote in pairs:
                if _matches_label(q, label, value):
                    if len(currencies) > 1:
                        raise ValueError("Conflicting currencies")
                    yield _Literal(value, quote, cell, next(iter(currencies), None))
            return

    for headers, values, cells, quote in rows:
        names = [_key(re.sub(r"\s*\([A-Z]{3}\)$", "", name)) for name in headers]
        row = dict(zip(names, values))
        if len(row) != len(names):
            continue
        keys = ("company", "holding") if q.field == "fair_value" else ("investor", "investor name", "limited partner")
        if q.entity and {_key(row[k]) for k in keys if k in row} != {q.entity}:
            continue
        if q.field in {"fee_rate", "management_fee"}:
            # A generic annual rate alongside a performance or origination fee
            # is not evidence of a management charge.
            fee_type = _key(row.get("fee type", ""))
            if fee_type and fee_type not in {"management", "management fee"}:
                continue
            if not any("management fee" in name for name in names) and not (
                "quarter" in names and "fee" in names
            ):
                continue
        if q.quarter and q.quarter != _key(row.get("quarter", "")):
            continue
        if q.entry:
            entry = row.get("distribution") if q.field == "distribution" else row.get("call", row.get("call number"))
            if not entry or _key(entry).lstrip("0") != q.entry:
                continue
        for header, name, value, cell in zip(headers, names, values, cells):
            if name == "amount":
                if "call" in row:
                    name = "capital call amount"
                elif "distribution" in row:
                    name = "distribution amount"
            if name == "fee" and "quarter" in row:
                name = "management fee"
            if name in {"annual rate", "annual rate (%)"} and q.field == "fee_rate":
                name = "management fee rate"
            if not _matches_label(q, name, value):
                continue
            unit = re.search(r"\(([A-Z]{3})\)$", header)
            if unit and row.get("currency") and normalize_currency_code(row["currency"]) != unit[1]:
                raise ValueError("Conflicting currencies")
            yield _Literal(
                value, quote, cell, unit[1] if unit else row.get("currency"),
                percent_column="%" in header,
            )


def _answer(q: _Question, chunk: SourceChunk, item: _Literal) -> GroundedAnswer:
    raw = item.value.strip()
    if len(raw) > 256 or _key(raw) in {"", "n/a", "none", "-", "[formula omitted]", "[cell error]"}:
        raise ValueError("Missing or overlong literal")
    currency = None
    if q.field in {"call_date", "due_date"}:
        kind, value = "date", parse_date(raw)
    elif q.field in {"tvpi", "fee_rate", "irr"}:
        kind = "multiple" if q.field == "tvpi" else "percent"
        suffix = r"[x×]?" if kind == "multiple" else "%?" if item.percent_column else "%"
        number = re.fullmatch(rf"([+-]?\d+(?:\.\d+)?)\s*{suffix}", raw, re.I)
        if not number:
            raise ValueError("Unsupported numeric unit")
        value = Decimal(number[1])
    elif q.field in {"fund_name", "investor_name", "currency", "bank_account_reference", "document_type"}:
        kind, value = "text", normalize_currency_code(raw) if q.field == "currency" else raw
    else:
        # A cell may carry a numeric sub-cent value. Grouping its three
        # decimal places as thousands could inflate the amount 1,000-fold.
        if chunk.sheet and raw.count(".") == 1 and "," not in raw and re.search(r"\.\d{3}\b", raw):
            raise ValueError("Ambiguous spreadsheet precision")
        with localcontext() as context:
            context.traps[Inexact] = True
            money = normalize_monetary_value(raw)
        kind, value = "money", money.amount
        unit = normalize_currency_code(item.currency) if item.currency else None
        if unit and money.currency and unit != money.currency:
            raise ValueError("Inconsistent currency")
        currency = money.currency or unit

    start = None
    if chunk.page:
        # The same literal can occur first in a rejected or negated sentence.
        # Preserve the matched occurrence, not the first substring on the page.
        offset = item.offset if item.offset is not None else chunk.text.index(item.quote)
        start = chunk.char_start + offset
        if not chunk.text.startswith(item.quote, offset) or start + len(item.quote) > chunk.char_end:
            raise ValueError("Quotation outside page span")
    citation = AnswerCitation(
        document_id=chunk.document_id, chunk_id=chunk.chunk_id, source=chunk.source,
        page=chunk.page, sheet=chunk.sheet, cell=item.cell, quote=item.quote,
        char_start=start, char_end=start + len(item.quote) if start is not None else None,
    )
    return GroundedAnswer(kind=kind, value=value, currency=currency, citation=citation)


_REVISED_NOTICE = re.compile(
    r"(?im)^\s*(?:(?:revised|amended) (?:capital call |distribution |drawdown |payment )?notice"
    r"|(?:amendment|revision) status\s*:\s*(?:current|active))\b"
)


def answer_question(question: str, chunks: Sequence[SourceChunk]) -> GroundedAnswer:
    """Answer from the supplied chunks alone. Rank never resolves a conflict."""
    try:
        q = _question(question)
    except ValueError:
        q = None
    if q is None:
        return GroundedAnswer(abstention_reason="Ask for one stated financial fact, with its period or identifier.")

    answers = []
    try:
        for chunk in chunks:
            if (chunk.is_archived or chunk.is_untrusted_instruction
                    or is_archived_page(chunk.text) or contains_untrusted_instruction(chunk.text)):
                continue
            if q.revised and not _REVISED_NOTICE.search(chunk.text):
                continue
            if chunk.page:
                answers.extend(_answer(q, chunk, item) for item in _page_values(q, chunk))
            answers.extend(_answer(q, chunk, item) for item in _table_values(q, chunk))
    except (ValueError, Inexact):
        return GroundedAnswer(abstention_reason="The source contains an incomplete or ambiguous value.")

    if not answers:
        return GroundedAnswer(abstention_reason="No eligible passage or cell directly supports this answer.")
    if len({a.value for a in answers}) > 1 or len({a.currency for a in answers if a.currency}) > 1:
        return GroundedAnswer(abstention_reason="The evidence contains conflicting values. Check the source or narrow the question.")
    result = next((a for a in answers if a.currency), answers[0])
    # Currency constraints can precede an investor name or other selector.
    requested_units = {
        unit.upper() for unit in re.findall(r"\bin ([a-z]{3})\b", _key(question))
        if unit not in {"the", "its", "our", "his", "her", "all", "any", "one"}
    }
    if result.kind == "money" and requested_units and requested_units != {result.currency}:
        return GroundedAnswer(abstention_reason="The evidence does not state this amount in the requested currency.")
    return result
