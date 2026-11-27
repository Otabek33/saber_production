"""The expenses report («Отчёт по затратам»): each report line's money for a month, in USD.

Columns as in the old workbook's «Расходы» sheet:
* CASH  — operations on the cash desks;
* БАНК  — operations on the bank desks;
* ПРОЧИЕ — supplier bills (Закупки › Счета) and the month's accruals (Начисления): costs charged
  that month, paid or not.

Lines counted as charged (salaries, taxes, depreciation: ReportLine.accrual) take their expense from
the accruals only; money paid on them settles what was charged, so it shows with the balance
movements («Выплаты по начислениям»), not as a second expense — as in the old workbook, where salary
payments were code 110 «ойлик», not an expense line.

Every operation goes to its category's report line. An amount in UZS is converted at the
operation's own rate when it has one, else at the day's rate (Финансы › Курсы валют); a USD
account's amount is USD already. For an expense line, money paid out counts and money coming back
(a refund) counts against it; for an income line the other way round. Balance sections (customers,
suppliers, founders, transfers…) are shown apart: they aren't expenses, but keep the cash adding up.
Nothing is stored: the report is worked out from the operations each time.
"""

import bisect
import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from finance_saber.cashbook.models import ACCOUNT_CURRENCY, DeskKind, ExchangeRate, Kind, Operation
from finance_saber.purchases.models import Bill

from .models import EXPENSE_SECTIONS, INCOME_SECTIONS, PNL_SECTIONS, Accrual, ReportLine, Section

ZERO = Decimal(0)
CENT = Decimal("0.01")
COLUMNS = ("cash", "bank", "other")


class Rates:
    """UZS per USD on any day: the latest rate up to it, else the first one after."""

    def __init__(self):
        rates = list(ExchangeRate.objects.order_by("date").values_list("date", "rate"))
        self.dates = [date for date, _rate in rates]
        self.values = [rate for _date, rate in rates]

    def on(self, date: datetime.date) -> Decimal | None:
        if not self.dates:
            return None
        index = bisect.bisect_right(self.dates, date)
        return self.values[index - 1 if index else 0]


def in_usd(amount: Decimal, currency: str, rate: Decimal | None) -> Decimal | None:
    if currency == "USD":
        return amount
    return amount / rate if rate else None


@dataclass
class Cell:
    """Money of one line in one column: what it adds up to, and how many operations make it."""

    usd: Decimal = ZERO
    count: int = 0

    def add(self, usd: Decimal):
        self.usd += usd
        self.count += 1


@dataclass
class Row:
    line: ReportLine | None  # None: operations whose category isn't linked yet
    label: str
    cells: dict = field(default_factory=lambda: {column: Cell() for column in COLUMNS})
    inflow: Decimal = ZERO  # balance lines: money in and out apart
    outflow: Decimal = ZERO
    category_ids: set = field(default_factory=set)
    companies: dict = field(default_factory=dict)  # customers and group lines: {company: [in, out]}
    paid: Decimal = ZERO  # lines counted as charged: money paid on them this month (settling the charge)

    @property
    def by_company(self) -> list:
        """(company or None, its code, in, out), the largest first: the old workbook's codes 81–150."""
        rows = [(company, company.fin_code if company else None, money_in, money_out)
                for company, (money_in, money_out) in self.companies.items()]  # fmt: skip
        return sorted(rows, key=lambda row: -(row[2] + row[3]))

    @property
    def total(self) -> Decimal:
        return sum((cell.usd for cell in self.cells.values()), ZERO)


@dataclass
class SectionBlock:
    section: str
    label: str
    rows: list[Row]

    @property
    def totals(self) -> dict:
        return {column: sum((row.cells[column].usd for row in self.rows), ZERO) for column in COLUMNS}

    @property
    def total(self) -> Decimal:
        return sum((row.total for row in self.rows), ZERO)


@dataclass
class Report:
    start: datetime.date
    end: datetime.date
    expenses: list[SectionBlock]
    income: list[SectionBlock]
    balance: list[SectionBlock]
    unlinked: list[Row]
    no_rate: int  # operations in UZS on a day with no rate: left out
    paid_on_accruals: list = field(default_factory=list)  # [Row] of lines counted as charged, with money paid

    @property
    def expense_total(self) -> dict:
        return {column: sum((block.totals[column] for block in self.expenses), ZERO) for column in COLUMNS}

    @property
    def expense_sum(self) -> Decimal:
        return sum(self.expense_total.values(), ZERO)

    @property
    def unlinked_total(self) -> Decimal:
        return sum((row.total for row in self.unlinked), ZERO)


def month_span(month: datetime.date) -> tuple[datetime.date, datetime.date]:
    first = month.replace(day=1)
    return first, (first + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)


def operations(start, end):
    """The posted income and expense operations of the period (transfers between accounts are apart),
    on the desks in «Фин оборот» (not another organisation's, like Инкасса & Розница)."""
    return (
        Operation.objects.posted()
        .filter(date__gte=start, date__lte=end, kind__in=[Kind.INCOME, Kind.EXPENSE], desk__in_fin_turnover=True)
        .select_related(
            "desk", "category__article", "category__report_line", "partner__parent", "counterparty__company__parent"
        )
    )


def column_of(operation) -> str:
    return "bank" if operation.desk.kind == DeskKind.BANK else "cash"


def usd_of(operation, rates: Rates) -> Decimal | None:
    currency = ACCOUNT_CURRENCY.get(operation.account, "UZS")
    if currency == "RUB":  # its rate is UZS per RUB: to UZS, then to USD at the day's rate
        day = rates.on(operation.date)
        return operation.amount * operation.rate / day if operation.rate and day else None
    rate = operation.rate or rates.on(operation.date)
    return in_usd(operation.amount, currency, rate)


def signed(section: str, kind: str, usd: Decimal) -> Decimal:
    """Expense lines: paid out is +, money back is −. Income lines the other way round."""
    if section in INCOME_SECTIONS:
        return usd if kind == Kind.INCOME else -usd
    return usd if kind == Kind.EXPENSE else -usd


def build(start: datetime.date, end: datetime.date) -> Report:
    rates = Rates()
    lines = list(ReportLine.objects.all())
    rows = {line.pk: Row(line=line, label=line.name) for line in lines}
    unlinked: dict[int, Row] = {}
    no_rate = 0
    for operation in operations(start, end):
        usd = usd_of(operation, rates)
        if usd is None:
            no_rate += 1
            continue
        line = operation.category.report_line
        if line is None:
            category = operation.category
            row = unlinked.setdefault(category.pk, Row(line=None, label=f"{category.article.name} › {category.name}"))
            row.cells[column_of(operation)].add(usd if operation.kind == Kind.EXPENSE else -usd)
            row.category_ids.add(category.pk)
            continue
        row = rows[line.pk]
        row.category_ids.add(operation.category_id)
        if line.accrual:  # counted as charged: a payment settles the charge, it isn't another expense
            row.paid += signed(line.section, operation.kind, usd)
        elif line.section in PNL_SECTIONS:
            row.cells[column_of(operation)].add(signed(line.section, operation.kind, usd))
        else:
            row.cells[column_of(operation)].add(usd if operation.kind == Kind.INCOME else -usd)
            if operation.kind == Kind.INCOME:
                row.inflow += usd
            else:
                row.outflow += usd
            if line.section == Section.PARTNERS:
                company = operation.partner or (operation.counterparty.company if operation.counterparty else None)
                pair = row.companies.setdefault(company, [ZERO, ZERO])
                pair[0 if operation.kind == Kind.INCOME else 1] += usd
    for bill in Bill.objects.posted().filter(date__gte=start, date__lte=end).select_related("report_line"):
        if bill.report_line_id is None:
            continue
        usd = in_usd(bill.amount, "UZS", rates.on(bill.date))
        if usd is None:
            no_rate += 1
            continue
        rows[bill.report_line_id].cells["other"].add(usd)

    for accrual in Accrual.objects.filter(month=start.replace(day=1)).select_related("line"):
        rate = accrual.rate or rates.on(end)
        usd = in_usd(accrual.amount, accrual.currency, rate)
        if usd is None:
            no_rate += 1
            continue
        rows[accrual.line_id].cells["other"].add(usd)

    def blocks(sections) -> list[SectionBlock]:
        result = []
        for section in sections:
            section_rows = [rows[line.pk] for line in lines if line.section == section]
            section_rows = [row for row in section_rows if row.line.is_active or row.total]
            result.append(SectionBlock(section=section, label=Section(section).label, rows=section_rows))
        return result

    balance_sections = [section for section in Section if section not in PNL_SECTIONS]
    return Report(
        start=start,
        end=end,
        expenses=blocks(EXPENSE_SECTIONS),
        income=blocks(INCOME_SECTIONS),
        balance=blocks(balance_sections),
        unlinked=sorted(unlinked.values(), key=lambda row: -abs(row.total)),
        no_rate=no_rate,
        paid_on_accruals=[row for row in rows.values() if row.paid],
    )


def detail(start, end, line: ReportLine | None, column: str, category_ids=None):
    """The operations (and bills) behind one cell of the report, each with its USD amount."""
    rates = Rates()
    items = []
    if column in ("cash", "bank", ""):
        queryset = operations(start, end)
        if line is not None:
            queryset = queryset.filter(category__report_line=line)
        else:
            queryset = queryset.filter(category__report_line__isnull=True)
            if category_ids:
                queryset = queryset.filter(category_id__in=category_ids)
        for operation in queryset.order_by("date", "pk"):
            if column and column_of(operation) != column:
                continue
            usd = usd_of(operation, rates)
            items.append({"operation": operation, "usd": usd})
    if column in ("other", "") and line is not None:
        for accrual in Accrual.objects.filter(month=start.replace(day=1), line=line):
            rate = accrual.rate or rates.on(end)
            items.append({"accrual": accrual, "usd": in_usd(accrual.amount, accrual.currency, rate)})
        for bill in Bill.objects.posted().filter(date__gte=start, date__lte=end, report_line=line).order_by("date"):
            items.append({"bill": bill, "usd": in_usd(bill.amount, "UZS", rates.on(bill.date))})
    return items


def money(value: Decimal | None) -> Decimal | None:
    return None if value is None else value.quantize(CENT, rounding=ROUND_HALF_UP)


def category_totals(start, end) -> dict[int, Decimal]:
    """{category id: its expense − income in USD} for the period: shown on the linking page."""
    rates = Rates()
    totals = defaultdict(lambda: ZERO)
    for operation in operations(start, end):
        usd = usd_of(operation, rates)
        if usd is not None:
            totals[operation.category_id] += usd if operation.kind == Kind.EXPENSE else -usd
    return totals
