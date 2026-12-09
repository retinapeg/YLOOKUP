"""Generate the synthetic, structured document packs used by retrieval tests.

Each pack is one fictional fund and investor with two documents:

* ``quarterly_report.pdf``: six pages with numbered sections, tables and a
  prior-quarter decoy figure;
* ``capital_account.xlsx``: a key/value summary sheet, two tables on one
  sheet, a holdings table long enough to need several chunks, and a fee table.

``manifest.json`` records each fact's value and every place it appears (file
plus page, or file plus sheet and cell), found by scanning the drawn PDF
strings and the saved workbook cells, so a hand-typed location cannot drift. Everything is invented; every page and
sheet says so. Run ``python -m scripts.generate_rag_packs`` to regenerate.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Dict, List, Sequence

from reportlab import rl_config
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas


rl_config.invariant = 1

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data" / "rag_packs"
MARKER = "FICTIONAL - SYNTHETIC DATA - NOT A REAL FUND OR INVESTOR"
FIXED_TIME = datetime(2000, 1, 1)
QUARTER = "Q3 2026"
QUARTER_END = date(2026, 9, 30)
CENT = Decimal("0.01")
FEE_QUARTERS = (
    ("Q4 2024", date(2024, 10, 1), 92), ("Q1 2025", date(2025, 1, 1), 90),
    ("Q2 2025", date(2025, 4, 1), 91), ("Q3 2025", date(2025, 7, 1), 92),
    ("Q4 2025", date(2025, 10, 1), 92), ("Q1 2026", date(2026, 1, 1), 90),
    ("Q2 2026", date(2026, 4, 1), 91), ("Q3 2026", date(2026, 7, 1), 92),
)

FUNDS = (
    dict(pack="pack-01", fund="Kestrel Vale Growth Partners III", manager="Kestrel Vale Capital LLP",
         investor="Hollowmere County Pension Fund", currency="GBP", commitment=15_000_000,
         fee_rate="1.75"),
    dict(pack="pack-02", fund="Aldermoor Infrastructure Fund II", manager="Aldermoor Asset Partners",
         investor="Brackenfield University Endowment", currency="EUR", commitment=20_000_000,
         fee_rate="1.50"),
    dict(pack="pack-03", fund="Saltmarsh Credit Opportunities IV", manager="Saltmarsh Lending Advisers",
         investor="Tidewell Mutual Insurance Pool", currency="USD", commitment=8_000_000,
         fee_rate="1.25"),
    dict(pack="pack-04", fund="Pennant Ridge Secondaries I", manager="Pennant Ridge Partners",
         investor="Larchmont Charitable Foundation", currency="GBP", commitment=12_000_000,
         fee_rate="2.00"),
)

PREFIXES = ("Amber", "Bramble", "Cinder", "Delph", "Ember", "Fallow", "Gorse", "Heron", "Ingle",
            "Juniper", "Kittiwake", "Lumen", "Marram", "Nettle", "Osier", "Plover", "Quill",
            "Rushmere", "Sedge", "Thistle", "Umber", "Vetch", "Wold", "Yarrow")
SUFFIXES = ("Analytics", "Robotics", "Logistics", "Health", "Energy", "Software", "Foods",
            "Materials", "Networks", "Labs")
SECTORS = ("Technology", "Healthcare", "Industrials", "Energy transition", "Consumer",
           "Business services")


def money(value: Decimal) -> str:
    return f"{value:,.2f}"


def q(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass
class Pack:
    spec: dict
    calls: List[dict]
    distributions: List[dict]
    fees: List[dict]
    holdings: List[dict]
    nav: Decimal
    prior_nav: Decimal
    tvpi: Decimal
    irr: Decimal


def _months_before(year: int, month: int, months: int) -> tuple:
    total = year * 12 + (month - 1) - months
    return total // 12, total % 12 + 1


def build_pack(index: int, spec: dict) -> Pack:
    """Build one fund's figures. Dates end inside the reporting quarter and
    every value a fact can ask about is distinct within the pack."""
    rng = random.Random(1000 + index)
    commitment = Decimal(spec["commitment"])
    count = rng.randint(6, 8)
    percentages = rng.sample(["3.5", "4", "5", "6", "7.5", "8", "9", "10", "11", "12.5"], count)
    calls: List[dict] = []
    for number, pct in enumerate(percentages, start=1):
        # Calls every six months, the last one in September 2026 (inside Q3 2026).
        year, month = _months_before(2026, 9, 6 * (count - number))
        call_date = date(year, month, rng.choice((4, 11, 14)))
        calls.append(dict(number=number, call_date=call_date, due_date=call_date + timedelta(days=14),
                          pct=Decimal(pct), amount=q(commitment * Decimal(pct) / 100)))
    distribution_dates = (date(2025, 6, 20), date(2025, 12, 19), date(2026, 6, 19))
    shares = rng.sample(["1", "1.5", "2", "2.5", "3"], rng.randint(2, 3))
    distributions = [dict(number=n, date=distribution_dates[n - 1], amount=q(commitment * Decimal(share) / 100))
                     for n, share in enumerate(shares, start=1)]
    rate = Decimal(spec["fee_rate"])
    fees = []
    for label, start, days in FEE_QUARTERS:
        # Actual/365 fee on paid-in capital at the start of the quarter.
        basis = sum((c["amount"] for c in calls if c["call_date"] < start), Decimal(0))
        paid = start + timedelta(days=14)
        fees.append(dict(quarter=label, basis=basis, rate=rate, days=days, paid=paid,
                         amount=q(basis * rate / 100 * days / 365)))
    names = rng.sample([f"{p} {s}" for p in PREFIXES for s in SUFFIXES], rng.randint(24, 30))
    holdings = []
    for name in names:
        cost = Decimal(rng.randrange(400_000, 6_000_000)) + Decimal(rng.randrange(1, 100)) / 100
        multiple = Decimal(rng.randrange(60, 260)) / 100
        holdings.append(dict(company=f"{name} Ltd", sector=rng.choice(SECTORS), cost=cost,
                             fair_value=q(cost * multiple)))
    paid_in = sum(call["amount"] for call in calls)
    distributed = sum(item["amount"] for item in distributions)
    nav = q(paid_in * Decimal(rng.randrange(95, 140)) / 100) + Decimal("0.37")
    prior_nav = q(nav * Decimal(rng.randrange(90, 99)) / 100)
    tvpi = ((nav + distributed) / paid_in).quantize(CENT, rounding=ROUND_HALF_UP)
    irr = (Decimal(rng.randrange(60, 180)) / 10).quantize(Decimal("0.1"))
    return Pack(spec, calls, distributions, fees, holdings, nav, prior_nav, tvpi, irr)


# --------------------------------------------------------------------------- #
# PDF


class Report:
    LEFT, WIDTH = 54, A4[0] - 108

    def __init__(self, path: Path, title: str) -> None:
        self.canvas = Canvas(str(path), pagesize=A4, pageCompression=0)
        self.canvas.setAuthor("FundOps Control Room Synthetic Corpus")
        self.canvas.setSubject("Entirely fictional retrieval fixture")
        self.canvas.setTitle(title)
        self.title = title
        self.page = 0
        self.y = 0.0
        self.drawn: Dict[int, List[str]] = {}

    def draw(self, x: float, y: float, text: str) -> None:
        self.canvas.drawString(x, y, text)
        self.drawn.setdefault(self.page, []).append(text)

    def new_page(self) -> None:
        if self.page:
            self.canvas.showPage()
        self.page += 1
        self.canvas.setFont("Helvetica-Bold", 9)
        self.draw(self.LEFT, A4[1] - 40, self.title.upper())
        self.canvas.setFont("Helvetica", 8)
        self.draw(self.LEFT, 30, f"{MARKER} | Page {self.page}")
        self.y = A4[1] - 80

    def heading(self, text: str) -> None:
        self.y -= 10
        self.canvas.setFont("Helvetica-Bold", 12)
        self.draw(self.LEFT, self.y, text)
        self.y -= 26

    def paragraph(self, text: str) -> None:
        self.canvas.setFont("Helvetica", 10)
        line = ""
        for word in text.split():
            candidate = f"{line} {word}".strip()
            if stringWidth(candidate, "Helvetica", 10) > self.WIDTH:
                self.draw(self.LEFT, self.y, line)
                self.y -= 14
                line = word
            else:
                line = candidate
        if line:
            self.draw(self.LEFT, self.y, line)
        self.y -= 30

    def table(self, rows: Sequence[Sequence[str]]) -> None:
        widths = [max(stringWidth(str(row[i]), "Helvetica", 9) for row in rows) for i in range(len(rows[0]))]
        xs, x = [], float(self.LEFT)
        for width in widths:
            xs.append(x)
            x += width + 22
        for number, row in enumerate(rows):
            self.canvas.setFont("Helvetica-Bold" if number == 0 else "Helvetica", 9)
            for position, cell in zip(xs, row):
                self.draw(position, self.y, str(cell))
            self.y -= 13
        self.y -= 26

    def save(self) -> None:
        self.canvas.showPage()
        self.canvas.save()


def write_pdf(pack: Pack, path: Path) -> Dict[int, List[str]]:
    """Write the report and return every string drawn, by page."""
    s, cur = pack.spec, pack.spec["currency"]
    commitment = Decimal(s["commitment"])
    latest = pack.calls[-1]
    paid_in = sum(call["amount"] for call in pack.calls)
    distributed = sum(item["amount"] for item in pack.distributions)
    top = sorted(pack.holdings, key=lambda h: h["fair_value"], reverse=True)[:10]
    report = Report(path, f"{s['fund']} - Quarterly investor report {QUARTER}")

    report.new_page()
    report.heading("1. Fund overview")
    report.paragraph(
        f"{s['fund']} is a fictional {pack.calls[0]['call_date'].year} vintage fund managed by {s['manager']}. "
        f"It reports in {cur}. This report is prepared for {s['investor']} (the Investor) for the "
        f"quarter ended {QUARTER_END.isoformat()}."
    )
    report.paragraph(
        f"The Investor's total commitment to the fund is {cur} {money(commitment)}. "
        f"Paid-in capital to date is {cur} {money(paid_in)} and the unfunded commitment is "
        f"{cur} {money(commitment - paid_in)}."
    )
    report.heading("Reporting basis")
    report.paragraph(
        "Figures are unaudited and prepared for the synthetic FundOps Control Room corpus. "
        "They do not describe any real fund, manager, investor or transaction."
    )

    report.new_page()
    report.heading("2. Capital activity")
    report.paragraph(
        f"During the quarter the fund issued call {latest['number']:02d} for "
        f"{latest['pct']}% of commitments. The full drawdown history for the Investor is below."
    )
    report.table([("Call", "Call date", "Due date", f"Amount ({cur})", "% of commitment")] + [
        (f"{c['number']:02d}", c["call_date"].isoformat(), c["due_date"].isoformat(),
         money(c["amount"]), f"{c['pct']}%") for c in pack.calls
    ])
    report.heading("Distributions")
    report.table([("Distribution", "Payment date", f"Amount ({cur})")] + [
        (f"D{d['number']}", d["date"].isoformat(), money(d["amount"])) for d in pack.distributions
    ])

    report.new_page()
    report.heading("3. Fees and expenses")
    report.paragraph(
        f"The management fee is charged at {pack.fees[0]['rate']}% per annum on paid-in capital at the "
        f"start of each quarter, pro rata for the days in the quarter. The {QUARTER} fee charged to the "
        f"Investor was {cur} {money(pack.fees[-1]['amount'])}."
    )
    report.table([("Quarter", f"Fee basis ({cur})", "Annual rate", "Days", f"Fee ({cur})")] + [
        (f["quarter"], money(f["basis"]), f"{f['rate']}%", str(f["days"]), money(f["amount"]))
        for f in pack.fees[-4:]
    ])

    report.new_page()
    report.heading("4. Portfolio")
    report.paragraph(
        f"The fund held {len(pack.holdings)} investments at quarter end. The ten largest by fair "
        "value are shown below; the full schedule is in the Holdings sheet of the capital account workbook."
    )
    report.table([("Company", "Sector", f"Cost ({cur})", f"Fair value ({cur})")] + [
        (h["company"], h["sector"], money(h["cost"]), money(h["fair_value"])) for h in top
    ])

    report.new_page()
    report.heading("5. Performance")
    report.paragraph(
        f"The Investor's net asset value at {QUARTER_END.isoformat()} was {cur} {money(pack.nav)}, "
        f"compared with {cur} {money(pack.prior_nav)} at the end of the previous quarter. "
        f"Total value to paid-in (TVPI) was {pack.tvpi}x and the net IRR since inception was {pack.irr}%."
    )
    report.table([("Commitment", "Paid-in", "Distributions", "NAV"),
                  (money(commitment), money(paid_in), money(distributed), money(pack.nav))])

    report.new_page()
    report.heading("6. Glossary and disclaimers")
    for text in (
        "Capital call: a request for the Investor to pay part of its commitment. A call notice states "
        "the call amount, the call date and the due date.",
        "Management fee: the fee paid to the manager, usually a percentage of commitments or of "
        "invested capital. Fee amounts in this report are illustrative.",
        "Net asset value (NAV): the value of the Investor's interest after fees and expenses. "
        "TVPI and IRR are standard performance measures for private funds.",
        f"{MARKER}. This document is generated for software testing only.",
    ):
        report.paragraph(text)
    report.save()
    return report.drawn


# --------------------------------------------------------------------------- #
# Workbook


def write_xlsx(pack: Pack, path: Path) -> None:
    """Write the capital account workbook."""
    from openpyxl import Workbook

    s, cur = pack.spec, pack.spec["currency"]
    commitment = Decimal(s["commitment"])
    paid_in = sum(call["amount"] for call in pack.calls)
    money_format = "#,##0.00"
    book = Workbook()

    summary = book.active
    summary.title = "Summary"
    rows = [
        ("Fund", s["fund"]), ("Investor", s["investor"]), ("Currency", cur),
        ("Commitment", commitment), ("Paid-in to date", paid_in),
        ("Unfunded commitment", commitment - paid_in), ("Reporting quarter", QUARTER),
        (f"NAV at {QUARTER_END.isoformat()}", pack.nav), ("Notice", MARKER),
    ]
    for number, (label, value) in enumerate(rows, start=1):
        summary.cell(number, 1, label)
        cell = summary.cell(number, 2, float(value) if isinstance(value, Decimal) else value)
        if isinstance(value, Decimal):
            cell.number_format = money_format

    drawdowns = book.create_sheet("Drawdowns")
    drawdowns.append(["Drawdown schedule"])
    drawdowns.append(["Call", "Call date", "Due date", f"Amount ({cur})", "% of commitment"])
    for call in pack.calls:
        drawdowns.append([f"{call['number']:02d}", call["call_date"], call["due_date"],
                          float(call["amount"]), float(call["pct"]) / 100])
        row = drawdowns.max_row
        drawdowns.cell(row, 2).number_format = drawdowns.cell(row, 3).number_format = "yyyy-mm-dd"
        drawdowns.cell(row, 4).number_format = money_format
        drawdowns.cell(row, 5).number_format = "0.000"
    drawdowns.append([])
    drawdowns.append(["Distributions"])
    drawdowns.append(["Distribution", "Payment date", f"Amount ({cur})"])
    for item in pack.distributions:
        drawdowns.append([f"D{item['number']}", item["date"], float(item["amount"])])
        row = drawdowns.max_row
        drawdowns.cell(row, 2).number_format = "yyyy-mm-dd"
        drawdowns.cell(row, 3).number_format = money_format

    holdings = book.create_sheet("Holdings")
    holdings.append([f"Portfolio holdings at {QUARTER_END.isoformat()}"])
    holdings.append(["Company", "Sector", f"Cost ({cur})", f"Fair value ({cur})"])
    for holding in pack.holdings:
        holdings.append([holding["company"], holding["sector"], float(holding["cost"]),
                         float(holding["fair_value"])])
        row = holdings.max_row
        holdings.cell(row, 3).number_format = holdings.cell(row, 4).number_format = money_format

    fees = book.create_sheet("Fees")
    fees.append(["Quarter", f"Fee basis ({cur})", "Annual rate (%)", "Days", f"Fee ({cur})", "Paid date"])
    for fee in pack.fees:
        fees.append([fee["quarter"], float(fee["basis"]), float(fee["rate"]), fee["days"],
                     float(fee["amount"]), fee["paid"]])
        row = fees.max_row
        fees.cell(row, 2).number_format = fees.cell(row, 5).number_format = money_format
        fees.cell(row, 3).number_format = "0.00"
        fees.cell(row, 6).number_format = "yyyy-mm-dd"

    book.properties.creator = "FundOps Control Room Synthetic Corpus"
    book.properties.title = MARKER
    book.properties.created = book.properties.modified = FIXED_TIME
    book.save(path)
    _normalize_zip(path)


def _normalize_zip(path: Path) -> None:
    """Rewrite the XLSX archive with fixed timestamps so regeneration is byte-stable."""
    with zipfile.ZipFile(path) as source:
        entries = [(info.filename, source.read(info.filename)) for info in source.infolist()]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as target:
        for name, payload in entries:
            if name == "docProps/core.xml":
                payload = _fix_core_dates(payload)
            info = zipfile.ZipInfo(name, date_time=FIXED_TIME.timetuple()[:6])
            info.compress_type = zipfile.ZIP_DEFLATED
            target.writestr(info, payload)


def _fix_core_dates(payload: bytes) -> bytes:
    stamp = FIXED_TIME.strftime("%Y-%m-%dT%H:%M:%SZ").encode()
    return re.sub(rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*", rb"\g<1>" + stamp, payload)


# --------------------------------------------------------------------------- #
# Manifest


def facts_for(pack: Pack) -> List[dict]:
    """The questions-worthy facts of one pack (values only; locations are found later)."""
    cur = pack.spec["currency"]
    commitment = Decimal(pack.spec["commitment"])
    paid_in = sum(call["amount"] for call in pack.calls)
    latest, first = pack.calls[-1], pack.calls[0]
    top = max(pack.holdings, key=lambda h: h["fair_value"])
    tail = min(pack.holdings, key=lambda h: h["fair_value"])  # never in the PDF top ten
    facts = [
        dict(id="commitment", kind="money", value=commitment),
        dict(id="unfunded_commitment", kind="money", value=commitment - paid_in),
        dict(id="latest_call_amount", kind="money", value=latest["amount"], call=latest["number"]),
        dict(id="latest_call_due_date", kind="date", value=latest["due_date"], call=latest["number"]),
        dict(id="first_call_amount", kind="money", value=first["amount"]),
        dict(id="first_distribution_amount", kind="money", value=pack.distributions[0]["amount"]),
        dict(id="management_fee_rate", kind="percent", value=pack.fees[-1]["rate"]),
        dict(id="current_quarter_fee", kind="money", value=pack.fees[-1]["amount"],
             quarter=pack.fees[-1]["quarter"]),
        dict(id="earliest_quarter_fee", kind="money", value=pack.fees[0]["amount"],
             quarter=pack.fees[0]["quarter"]),
        dict(id="nav", kind="money", value=pack.nav),
        dict(id="prior_quarter_nav", kind="money", value=pack.prior_nav),
        dict(id="tvpi", kind="multiple", value=pack.tvpi),
        dict(id="net_irr", kind="percent", value=pack.irr),
        dict(id="largest_holding_fair_value", kind="money", value=top["fair_value"], company=top["company"]),
        dict(id="smallest_holding_fair_value", kind="money", value=tail["fair_value"], company=tail["company"]),
    ]
    values = [fact["value"] for fact in facts]
    assert len(set(values)) == len(values), f"{pack.spec['pack']}: two facts share a value"
    other = {call["pct"] for call in pack.calls} | {fee["basis"] for fee in pack.fees}
    assert not other & set(values), f"{pack.spec['pack']}: a fact equals another printed figure"
    for fact in facts:
        if fact["kind"] == "money":
            fact["currency"] = cur
    return facts


def _pdf_text(fact: dict) -> str:
    value = fact["value"]
    if fact["kind"] == "money":
        return money(value)
    return value.isoformat() if isinstance(value, date) else str(value)


def _cell_matches(fact: dict, raw: object) -> bool:
    if raw is None or isinstance(raw, (bool, str)):
        return False
    if isinstance(raw, datetime):
        raw = raw.date()
    if isinstance(fact["value"], date):
        return raw == fact["value"]
    if isinstance(raw, date):
        return False
    return Decimal(str(raw)).quantize(Decimal("0.0001")) == Decimal(fact["value"]).quantize(Decimal("0.0001"))


def locate(facts: List[dict], drawn: Dict[int, List[str]], workbook: Path) -> None:
    """Record every page and every cell where each fact's value appears."""
    from openpyxl import load_workbook

    book = load_workbook(str(workbook), data_only=True)
    for fact in facts:
        text = re.escape(_pdf_text(fact))
        pattern = re.compile(rf"(?<![\d.,]){text}(?![\d]|[.,]\d)")
        locations = [{"file": "quarterly_report.pdf", "page": page}
                     for page, strings in sorted(drawn.items())
                     if any(pattern.search(string) for string in strings)]
        for sheet in book.worksheets:
            for row in sheet.iter_rows():
                for cell in row:
                    if _cell_matches(fact, cell.value):
                        locations.append({"file": "capital_account.xlsx", "sheet": sheet.title,
                                          "cell": cell.coordinate})
        assert locations, fact["id"]
        fact["locations"] = locations
        fact["value"] = _pdf_text(fact).replace(",", "") if fact["kind"] == "money" else _pdf_text(fact)
    book.close()


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    manifest = {"notice": MARKER, "quarter": QUARTER, "packs": []}
    for index, spec in enumerate(FUNDS, start=1):
        folder = OUTPUT / spec["pack"]
        folder.mkdir(exist_ok=True)
        pack = build_pack(index, spec)
        drawn = write_pdf(pack, folder / "quarterly_report.pdf")
        write_xlsx(pack, folder / "capital_account.xlsx")
        facts = facts_for(pack)
        locate(facts, drawn, folder / "capital_account.xlsx")
        manifest["packs"].append({
            "pack": spec["pack"], "fund": spec["fund"], "investor": spec["investor"],
            "currency": spec["currency"],
            "files": {name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
                      for name in ("quarterly_report.pdf", "capital_account.xlsx")},
            "facts": facts,
        })
    (OUTPUT / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(FUNDS)} packs to {OUTPUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
