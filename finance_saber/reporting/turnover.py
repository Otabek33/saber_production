"""«Оборот»: a month's money by code and by account, in USD, as the old «Фин оборот» workbook's sheet.

Rows are the codes of «Фин оборот»: the report lines (1–80: expenses, taxes, import, transfers,
income, dividends) and, for money with customers, suppliers and group companies, the company's own
code (Company.fin_code, 81 and up), so OU7, Корзинка or Dohler each have their row as in the sheet.
Columns are the money accounts: each cash desk (its cash, and its card account apart: «П-касса») and
the bank's accounts (main, conversion block, USD, export, RUB).

A cell is what left the account minus what came in, in USD (an expense is +, money received is −):
UZS at the operation's own rate, else the day's (Финансы › Курсы валют); a RUB account through UZS at
its rate. A transfer shows on both accounts, out of one and into the other, under its line («Конвертация»,
«Обмен валюты», «Переброска средств»), each side in its own currency at the day's rate: a conversion's
spread (the bank's rate against the day's) is what its row adds up to, as in the workbook.

At the bottom, per account: the total, the opening balance in USD (at the rate of the month's eve), the
exchange difference (what the balance gains or loses as the rate moves: «Потеря от курс разница»), and
the closing balance (at the month's last rate), which is the account's balance in the books.
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from django.db.models import F

from finance_saber.cashbook.ledger import balances
from finance_saber.cashbook.models import ACCOUNT_CURRENCY, Account, CashDesk, Company, Kind, Operation
from finance_saber.core.memo import memoized

from .expenses import Rates, month_span
from .models import PNL_SECTIONS, ReportLine, Section

ZERO = Decimal(0)
CASH = (Account.CASH_UZS, Account.CASH_USD)  # one column: the desk's cash, in UZS and USD
FX_CODE = 149  # «Потеря от курс разница» in «Фин оборот»
# Sections whose money is with a company: the row is the company's code when it has one.
WITH_COMPANY = {Section.PARTNERS, Section.SUPPLIERS}


@dataclass
class Column:
    key: str
    label: str
    desk: CashDesk
    accounts: tuple
    short: str = ""  # the account alone, under its desk in the header
    opening: Decimal = ZERO
    closing: Decimal = ZERO
    native: dict = field(default_factory=dict)  # {currency: closing balance as kept}


@dataclass
class Row:
    key: tuple
    code: object  # a report line's or a company's code; None for a category not linked yet
    label: str
    group: str
    line: ReportLine | None = None
    cells: dict = field(default_factory=lambda: defaultdict(lambda: ZERO))
    entries: list = field(default_factory=list)  # [Entry]: the operations that make the row
    subgroup: str = ""  # the line's heading within its section («Зарплата», «Импорт»…)
    position: int = 0  # the line's order (Справочники › Статьи отчётности)
    subgroup_empty: bool = False  # no row under its heading has money this month

    @property
    def empty(self) -> bool:
        return not any(self.cells.values())

    @property
    def total(self) -> Decimal:
        return sum(self.cells.values(), ZERO)

    @property
    def slug(self) -> str:
        """The row in a URL: «company:105.3», «line:12», «category:7»."""
        kind, value = self.key
        return f"{kind}:{value}"


@dataclass
class Entry:
    """One operation of a row and what it puts on each account, in USD (out +, in −), as the row counts it."""

    operation: Operation
    cells: dict

    @property
    def total(self) -> Decimal:
        return sum(self.cells.values(), ZERO)


@dataclass
class Group:
    """A group of rows with its money per account: the line a collapsed group shows."""

    label: str
    rows: list
    cells: dict
    slug: str

    @property
    def total(self) -> Decimal:
        return sum(self.cells.values(), ZERO)

    @property
    def filled(self) -> int:
        """How many of its rows have money this month."""
        return sum(1 for row in self.rows if not row.empty)


@dataclass
class Turnover:
    month: datetime.date
    columns: list
    groups: list  # [(group label, [Row])]
    total: dict
    fx: dict
    no_rate: int

    @property
    def grand_total(self) -> Decimal:
        return sum(self.total.values(), ZERO)

    @property
    def opening_total(self) -> Decimal:
        return sum((column.opening for column in self.columns), ZERO)

    @property
    def closing_total(self) -> Decimal:
        return sum((column.closing for column in self.columns), ZERO)

    @property
    def closing_negative(self) -> bool:
        return self.closing_total < 0

    @property
    def fx_total(self) -> Decimal:
        return sum(self.fx.values(), ZERO)

    @property
    def with_fx(self) -> dict:
        """Each account's total with its exchange difference: opening − this = closing."""
        return {key: value + self.fx.get(key, ZERO) for key, value in self.total.items()}

    @property
    def with_fx_total(self) -> Decimal:
        return self.grand_total + self.fx_total

    @property
    def sections(self) -> list[Group]:
        """The groups with their subtotals per account, for a page that folds them."""
        result = []
        for index, (label, rows) in enumerate(self.groups):
            cells = {column.key: sum((row.cells[column.key] for row in rows), ZERO) for column in self.columns}
            result.append(Group(label=label, rows=rows, cells=cells, slug=f"g{index}"))
        return result

    @property
    def desks(self) -> list[tuple]:
        """(desk name, how many columns it has), in column order: the header's top row."""
        spans: list[list] = []
        for column in self.columns:
            if spans and spans[-1][0] == column.desk.pk:
                spans[-1][2] += 1
            else:
                spans.append([column.desk.pk, column.desk.name, 1])
        return [(name, count) for _pk, name, count in spans]


def columns() -> list[Column]:
    """Every active desk's accounts: cash together, every other account on its own."""
    result = []
    for desk in CashDesk.objects.filter(is_active=True, in_fin_turnover=True):  # not another organisation's
        cash = tuple(account for account in desk.accounts if account in CASH)
        if cash:
            label = desk.name if len(desk.accounts) == len(cash) else f"{desk.name} · {_cash_label()}"
            short = desk.name if len(desk.accounts) == len(cash) else _cash_label()
            result.append(Column(key=f"{desk.pk}:cash", label=label, desk=desk, accounts=cash, short=short))
        for account in desk.accounts:
            if account in CASH:
                continue
            label = desk.name if len(desk.accounts) == 1 else f"{desk.name} · {Account(account).label}"
            short = desk.name if len(desk.accounts) == 1 else str(Account(account).label)
            result.append(Column(key=f"{desk.pk}:{account}", label=label, desk=desk, accounts=(account,), short=short))
    return result


def _cash_label():
    from django.utils.translation import gettext

    return gettext("Cash")


def column_of(columns_by: dict, desk_id: int, account: str) -> str | None:
    key = f"{desk_id}:cash" if account in CASH else f"{desk_id}:{account}"
    return key if key in columns_by else None


class Values:
    """Amounts of an account's currency in USD."""

    def __init__(self):
        self.rates = Rates()

    def usd(self, amount, currency: str, rate, date) -> Decimal | None:
        if currency == "USD":
            return amount
        day = self.rates.on(date)
        if currency == "RUB":  # its rate is UZS per RUB
            return amount * rate / day if rate and day else None
        rate = rate or day
        return amount / rate if rate else None

    def balance(self, amount, currency: str, date, rub_rate=None) -> Decimal:
        """A balance in USD on ``date``: at that day's rate (a RUB one through its latest UZS rate)."""
        if not amount:
            return ZERO
        if currency == "USD":
            return amount
        day = self.rates.on(date)
        if not day:
            return ZERO
        if currency == "RUB":
            return amount * (rub_rate or ZERO) / day
        return amount / day


def _rub_rate(account: str, until: datetime.date):
    from django.db.models import Q

    return (
        Operation.objects.posted()
        .filter(Q(account=account) | Q(to_account=account), rate__isnull=False, date__lte=until)
        .order_by("-date", "-pk")
        .values_list("rate", flat=True)
        .first()
    )


def find(report: Turnover, slug: str) -> Row | None:
    """The row a URL names (Row.slug), or None."""
    for _label, rows in report.groups:
        for row in rows:
            if row.slug == slug:
                return row
    return None


def line_totals(month: datetime.date, line_ids) -> dict:
    """{report line id: the month's money on its row, USD} — what ``build`` puts on those lines' rows (paid out
    positive), worked out from their operations alone, without the desks' balances: for a few lines, fast."""
    report = build(month, lines=list(line_ids))
    return {row.key[1]: row.total for _label, rows in report.groups for row in rows if row.key[0] == "line"}


@memoized
def build(month: datetime.date, lines: list | None = None) -> Turnover:
    """The month's «Оборот». With ``lines``, only those report lines' operations, and no balances (line_totals)."""
    start, end = month_span(month)
    eve = start - datetime.timedelta(days=1)
    cols = columns()
    by_key = {column.key: column for column in cols}
    values = Values()
    rows: dict[tuple, Row] = {}
    no_rate = 0
    section_labels = dict(Section.choices)

    def line_row(line) -> Row:
        return Row(key=("line", line.pk), code=line.code, label=line.name, group=str(line.get_section_display()),
                   line=line, subgroup=line.group, position=line.position)  # fmt: skip

    def row_for(operation) -> Row:
        line = operation.category.report_line
        company = None
        if line is None or line.section in WITH_COMPANY:
            company = operation.partner or (operation.counterparty.company if operation.counterparty_id else None)
            if company is not None and company.fin_code is None:
                company = None
        if company is not None:
            code = company.fin_code
            key = ("company", code)
            if key not in rows:
                owner = company  # a code's row is named after its head company, whichever filial paid
                while owner.parent_id and owner.parent and owner.parent.fin_code == code:
                    owner = owner.parent
                rows[key] = Row(key=key, code=code, label=str(owner), group=str(section_labels[Section.PARTNERS]))
            return rows[key]
        if line is not None:
            key = ("line", line.pk)
            if key not in rows:
                rows[key] = line_row(line)
            return rows[key]
        category = operation.category
        key = ("category", category.pk)
        if key not in rows:
            from django.utils.translation import gettext

            rows[key] = Row(key=key, code=None, label=f"{category.article.name} › {category.name}",
                            group=gettext("Not linked yet"))  # fmt: skip
        return rows[key]

    operations = Operation.objects.posted().filter(date__gte=start, date__lte=end, desk__in_fin_turnover=True)
    if lines is not None:
        operations = operations.filter(category__report_line__in=lines)
    operations = (
        operations.select_related(
            "desk", "category__article", "category__report_line", "partner__parent", "counterparty__company__parent"
        )  # fmt: skip
    )
    for operation in operations:
        currency = ACCOUNT_CURRENCY[operation.account]
        rate = operation.rate
        cash_exchange = operation.kind == Kind.TRANSFER and not operation.desk.is_bank and operation.rate
        if operation.kind == Kind.TRANSFER and currency == "UZS" and not cash_exchange:
            # The bank's transfers: each side at the day's rate, as «Фин оборот» does: UZS leaving the block are
            # worth what the UZS that came in were, and a conversion's spread stays in its row («Переброска»).
            # A cash exchange is at its own rate (the sheet «Касса» does so): the cash nets to nothing.
            rate = None
        usd = values.usd(operation.amount, currency, rate, operation.date)
        if usd is None:
            no_rate += 1
            continue
        row = row_for(operation)
        cells: dict = {}
        out_key = column_of(by_key, operation.desk_id, operation.account)
        if operation.kind == Kind.INCOME:
            if out_key:
                cells[out_key] = -usd
        elif operation.kind == Kind.EXPENSE:
            if out_key:
                cells[out_key] = usd
        else:  # a transfer: out of one account, into the other, each in its own currency at the day's rate
            if out_key:
                cells[out_key] = usd
            in_key = column_of(by_key, operation.desk_id, operation.to_account)
            if in_key:
                to_currency = ACCOUNT_CURRENCY[operation.to_account]
                if to_currency == "USD":
                    arrived = operation.to_amount
                elif to_currency == "RUB":  # roubles at the conversion's own UZS per RUB, then the day's dollar
                    arrived = values.usd(operation.to_amount, "RUB", operation.rate, operation.date) or usd
                else:  # UZS: a cash exchange at its own rate, the bank's at the day's
                    arrived = values.usd(operation.to_amount, "UZS", operation.rate if cash_exchange else None,
                                         operation.date) or usd  # fmt: skip
                cells[in_key] = cells.get(in_key, ZERO) - arrived
        for key, value in cells.items():
            row.cells[key] += value
        row.entries.append(Entry(operation=operation, cells=cells))

    if lines is not None:  # a few lines' money only: no balances, no empty rows
        groups = [("", [row for row in rows.values() if row.key[0] == "line" and row.key[1] in lines])]
        return Turnover(month=start, columns=cols, groups=groups, total={}, fx={}, no_rate=no_rate)

    # Balances in USD: opening at the eve's rate, closing at the month's last; the gap the rate made.
    before = Operation.objects.filter(date__lte=eve)
    upto = Operation.objects.filter(date__lte=end)
    total = {column.key: sum((row.cells[column.key] for row in rows.values()), ZERO) for column in cols}
    fx = {}
    for column in cols:
        opening_native = balances(before.filter(desk=column.desk))
        closing_native = balances(upto.filter(desk=column.desk))
        for account in column.accounts:
            currency = ACCOUNT_CURRENCY[account]
            rub_eve = _rub_rate(account, eve) if currency == "RUB" else None
            rub_end = _rub_rate(account, end) if currency == "RUB" else None
            column.opening += values.balance(opening_native[account], currency, eve, rub_eve)
            column.closing += values.balance(closing_native[account], currency, end, rub_end)
            column.native[currency] = column.native.get(currency, ZERO) + closing_native[account]
        # opening − (out − in) is where the money would be at the old rate; the rest is the rate.
        fx[column.key] = column.opening - total[column.key] - column.closing

    # The same rows every month, only the figures change: every active report line and every company code,
    # with money or not. A line or a company code added later (Справочники) gets its row by itself.
    for line in ReportLine.objects.filter(is_active=True):
        rows.setdefault(("line", line.pk), line_row(line))
    for company in Company.objects.filter(report_code__isnull=False).order_by(
        F("parent_id").asc(nulls_first=True), "pk"
    ):
        key = ("company", company.report_code)
        if key not in rows:
            rows[key] = Row(key=key, code=company.report_code, label=str(company),
                            group=str(section_labels[Section.PARTNERS]))  # fmt: skip

    order = [str(label) for value, label in Section.choices if value in PNL_SECTIONS]
    order += [str(label) for value, label in Section.choices if value not in PNL_SECTIONS]
    grouped = defaultdict(list)
    for row in rows.values():
        grouped[row.group].append(row)
    groups = sorted(grouped.items(), key=lambda item: order.index(item[0]) if item[0] in order else len(order))

    def in_order(items):
        """Lines without a heading first, then each heading where its first line stands; by code within."""
        heading_at: dict[str, int] = {}
        for row in items:
            if row.subgroup:
                heading_at[row.subgroup] = min(heading_at.get(row.subgroup, row.position), row.position)
        return sorted(items, key=lambda row: (bool(row.subgroup), heading_at.get(row.subgroup, 0), row.subgroup,
                                              row.code is None, row.code or 0, row.label))  # fmt: skip

    groups = [(label, in_order(items)) for label, items in groups]
    with_money = {(label, row.subgroup) for label, items in groups for row in items if not row.empty}
    for label, items in groups:
        for row in items:
            row.subgroup_empty = (label, row.subgroup) not in with_money
    return Turnover(month=start, columns=cols, groups=groups, total=total, fx=fx, no_rate=no_rate)
