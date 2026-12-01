"""The profit and loss statement (Form №2, «ОФР»), in USD, for a month — from what the system keeps, laid out as the
workbook's «ОФР» and compared with it.

* **10 Revenue**: «Продажа» — SmartUp's amounts with VAT, as the workbook takes «Продажа» H (its VAT is a tax below,
  line 160 «НДС»).
* **20 Cost of sales**: «Продажа»'s cost — the units at the month's average price of «Остатки в USD» — plus the
  month's production expenses.
* **50 / 60 / 70 / 80 / 110–140 / 160**: each report line of «Отчёт по затратам» of the section: what was paid by
  cash and bank (a line «paid with VAT»: the bank part without its 12 %, as «Расходы» does) and what was charged
  without money — the workbook's «ПРОЧИЕ» column:
  - typed on «Начисления» for the line, else
  - the «Дт-Кт» rows charged to it (DtKtRow.expense_line, set on each row): their month's «Услуги» — with
    «Прочие» (and, a tax row, «Склад») unless the row says «Услуги» only — salaries, SmartUp, rent, excise, a
    distributor's promotions; the VAT account's VAT credit for «НДС». What no line takes is listed to check;
  - depreciation: the balance sheet's line 110; exchange differences: every «Дт-Кт» row's.
* **210 Paid to the founders**: the money of «Капитал учредителей и дивиденды». **220–230 Owed to the founders**:
  the balance sheet's 650 at the previous month's end, plus the month's net profit, less what was paid — to set
  beside the balance sheet's 650.
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from .expenses import month_span

ZERO = Decimal(0)
TOLERANCE = Decimal(1)
VAT_SHARE = Decimal(100) / Decimal(112)  # what a 12 % VAT payment is without it
DEPRECIATION, FX = "Амортизация", "Курсовые разницы"

# (code, label, how): a section of report lines, a tuple of (sign, code) to add, or a function name below.
LINES = [
    ("10", "Чистая выручка от реализации продукции (товаров, работ и услуг)", "revenue"),
    ("20", "Себестоимость реализованной продукции (товаров, работ и услуг)", "cost"),
    ("30", "Валовая прибыль (убыток) от реализации продукции", ((1, "10"), (-1, "20"))),
    ("40", "Расходы периода, всего, в том числе:", ((1, "50"), (1, "60"), (1, "70"))),
    ("50", "Расходы по реализации", "selling"),
    ("60", "Административные расходы", "admin"),
    ("70", "Прочие операционные расходы", "other"),
    ("80", "Прочие доходы", "other_income"),
    ("90", "Прибыль (убыток) от основной деятельности", ((1, "30"), (1, "80"), (-1, "40"))),
    ("100", "Расходы по финансовой деятельности, в том числе:", ((1, "110"), (1, "120"), (1, "130"), (1, "140"))),
    ("110", "Курсовые разницы", "line:Курсовые разницы"),
    ("120", "Финансовые потери", "line:Финансовые потери"),
    ("130", "Транзитные расходы", "line:Транзитные расходы"),
    ("140", "Прочие потери", "line:Прочие потери"),
    ("150", "Прибыль (убыток) до уплаты налога на доходы (прибыль)", ((1, "90"), (-1, "100"))),
    ("160", "Налоги", "tax"),
    ("200", "Чистая прибыль", ((1, "150"), (-1, "160"))),
    ("210", "Сдано за отчетный период", "paid_out"),
    ("220", "Долг/предоплата с прошлого месяца", "owed_start"),
    ("230", "Долг/предоплата за отчетный период", ((1, "220"), (1, "200"), (-1, "210"))),
]
SUBTOTALS = {"30", "40", "90", "100", "150", "200", "230"}
EXPENSES = {"20", "40", "50", "60", "70", "100", "110", "120", "130", "140", "160", "210", "220", "230"}
# Form №2's columns: a line stands in «Доходы (прибыль)» or «Расходы (убытки)», «Х» in the other — a result (30, 90,
# 150, 200) in «Доходы», a loss there as a negative, the other column left empty; the founders' 220 / 230 in «долг» /
# «предоплата».
INCOME = {"10", "30", "80", "90", "150", "200"}
RESULTS = {"30", "90", "150", "200"}
OWED = {"220", "230"}
# Where a line's figure is seen in full: (url name, query after the month); 220 opens the previous month's balance
# sheet, 230 the month's. A total opens into its lines on the page itself.
LINKS = {
    "10": ("reporting:sales", ""),
    "20": ("reporting:sales", "&by=products"),
    "50": ("reporting:expenses", "#section-selling"),
    "60": ("reporting:expenses", "#section-admin"),
    "70": ("reporting:expenses", "#section-other"),
    "80": ("reporting:expenses", "#section-other_income"),
    **dict.fromkeys(("110", "120", "130", "140"), ("reporting:expenses", "#section-financial")),
    "160": ("reporting:expenses", "#section-tax"),
    "210": ("reporting:expenses", ""),
    "220": ("reporting:balance_sheet", ""),
    "230": ("reporting:balance_sheet", ""),
}


@dataclass
class Part:
    """One report line's part in a P&L line: paid, charged, and from where."""

    label: str
    paid: Decimal = ZERO  # cash and bank (the bank without VAT for a line paid with it)
    charged: Decimal = ZERO  # without money: typed, or «Дт-Кт» rows
    source: str = ""  # "typed", "dtkt", "balance", ""
    rows: list = field(default_factory=list)  # («Дт-Кт» row, amount)
    url: str = ""  # the page behind it: the operations, the sales, the balance sheet
    note: str = ""  # e.g. units sold
    source_url: str = ""  # where its amount comes from (``source_link``): the operations, a «Дт-Кт» row, the register…

    def source_link(self, month: datetime.date, code: str) -> str:
        """The page its amount comes from: the operations when only paid; the «Дт-Кт» row when charged by one row;
        typed accruals; the «ОС» register; the P&L line opened when paid and charged, or by several rows."""
        from django.urls import reverse

        tag = f"?month={month:%Y-%m}"
        if self.source == "register":
            return reverse("reporting:fixed_assets") + tag
        if self.source == "balance":
            return reverse("reporting:balance_sheet") + tag
        if self.source == "typed" and not self.paid:
            return reverse("reporting:accruals") + tag
        if self.rows and not self.paid and len(self.rows) == 1:
            return reverse("settlements:dtkt_row", args=[self.rows[0][0].pk]) + tag
        if self.charged and (self.paid or self.rows):
            return f"{reverse('reporting:profit_and_loss')}{tag}&open={code}#line-{code}"
        return self.url

    @property
    def total(self) -> Decimal:
        return self.paid + self.charged


@dataclass
class Line:
    code: str
    label: str
    amount: Decimal = ZERO
    parts: list = field(default_factory=list)
    workbook: Decimal | None = None  # the workbook's figure for the same month
    previous: Decimal | None = None  # the previous month: the system's, else the workbook's (``previous_from``)
    url: str = ""  # the page behind the month's figure (``LINKS``)
    previous_url: str = ""  # and behind the previous month's

    def link(self, month: datetime.date) -> str:
        """The page behind this line's figure of ``month``."""
        from django.urls import reverse

        if self.code not in LINKS:
            return ""
        name, extra = LINKS[self.code]
        if self.code == "220":  # owed at the start: the previous month's end
            month = (month - datetime.timedelta(days=1)).replace(day=1)
        return f"{reverse(name)}?month={month:%Y-%m}{extra}"

    @property
    def change(self) -> Decimal | None:
        return None if self.previous is None else self.amount - self.previous

    @property
    def favourable(self) -> bool:
        """Whether the change raises profit: more income, or less expense."""
        change = self.change or ZERO
        return change < 0 if self.code in EXPENSES else change > 0

    @property
    def change_percent(self) -> Decimal | None:
        if not self.previous or self.change is None:
            return None
        return self.change / abs(self.previous) * 100

    @property
    def subtotal(self) -> bool:
        return self.code in SUBTOTALS

    @property
    def column(self) -> str:
        """Its column on Form №2: "income", "expense" or "owed" (220 / 230: «долг» / «предоплата»)."""
        return "owed" if self.code in OWED else "income" if self.code in INCOME else "expense"

    @property
    def result(self) -> bool:
        """A result line: its other column is left empty, not «Х»."""
        return self.code in RESULTS

    @property
    def number(self) -> int:
        """Its row number on the form (the «долг / предоплата» heading takes one before 220)."""
        position = next(index for index, (code, _label, _how) in enumerate(LINES, 1) if code == self.code)
        return position + (self.code in OWED)

    @property
    def formula(self) -> str:
        """How a total is worked out, e.g. «10 − 20»."""
        how = next((how for code, _label, how in LINES if code == self.code), None)
        if not isinstance(how, tuple):
            return ""
        text = " ".join(f"{'+' if sign > 0 else '−'} {code}" for sign, code in how)
        return text[2:] if text.startswith("+ ") else text

    @property
    def difference(self) -> Decimal | None:
        if self.workbook is None:
            return None
        value = self.amount - self.workbook
        return value if abs(value) >= TOLERANCE else ZERO


@dataclass
class Statement:
    month: datetime.date
    lines: list
    rate: Decimal | None
    balance_owed: Decimal | None = None  # the balance sheet's 650 at the month's end
    previous_month: datetime.date | None = None
    previous_from: str = ""  # "system" or "workbook": where the previous month's column comes from
    unassigned: list = field(default_factory=list)  # («Дт-Кт» row, USD): credits no P&L line takes

    @property
    def has_previous(self) -> bool:
        return any(line.previous is not None for line in self.lines)

    @property
    def by_code(self) -> dict:
        return {line.code: line for line in self.lines}

    @property
    def owed_difference(self) -> Decimal | None:
        """The balance sheet's 650 less the P&L's 230: what the P&L doesn't explain (stock valued otherwise…)."""
        if self.balance_owed is None:
            return None
        return self.balance_owed - self.by_code["230"].amount

    @property
    def has_workbook(self) -> bool:
        return any(line.workbook is not None for line in self.lines)


UNASSIGNED = "unassigned"  # dtkt_charges' key: credits of the month no P&L line takes


def dtkt_charges(month: datetime.date) -> dict:
    """{report line pk: [(row, USD)]}: the month's charges «Дт-Кт» puts on the P&L lines — each row by its own
    setting (DtKtRow.expense_line, and expense_from: «Услуги» only, or with «Прочие»; a tax row's «Склад» too);
    the exchange differences under ``FX``; and, under ``UNASSIGNED``, the group and other rows' «Услуги» / «Прочие»
    credit no line takes — to check whether it is an expense."""
    from finance_saber.settlements import dtkt
    from finance_saber.settlements.models import DtKtRow, EntryKind, Section

    found = defaultdict(list)
    for line in dtkt.build(month).lines:
        if not line.counted:
            continue
        if line.fx:
            found[FX].append((line.row, line.fx))  # as «Расходы» counts them: a loss is positive
        row = line.row
        if row.collects_vat:
            if row.expense_line_id and line.credit[EntryKind.VAT]:
                found[row.expense_line_id].append((row, line.credit[EntryKind.VAT]))
            continue
        if row.expense_from == DtKtRow.ExpenseFrom.NONE and not row.expense_line_id:
            continue
        kinds = [EntryKind.SERVICES]
        if row.expense_from != DtKtRow.ExpenseFrom.SERVICES:
            kinds.append(EntryKind.OTHER)
            if row.section != Section.GROUP:  # a tax kept in «Склад»; a firm's warehouse is its goods
                kinds.append(EntryKind.WAREHOUSE)
        taken = sum((line.credit[kind] for kind in kinds), ZERO) if row.expense_line_id else ZERO
        if taken:
            found[row.expense_line_id].append((row, taken))
        if row.expense_from == DtKtRow.ExpenseFrom.NONE:  # a settlement: sugar bought, a fixed asset…
            continue
        if row.section in (Section.GROUP, Section.OTHER) and not row.collects_customs:
            left = line.credit[EntryKind.SERVICES] + line.credit[EntryKind.OTHER]
            if row.expense_line_id:
                left -= sum((line.credit[kind] for kind in kinds if kind != EntryKind.WAREHOUSE), ZERO)
            if left >= TOLERANCE:
                found[UNASSIGNED].append((row, left))
    return found


def counted(month: datetime.date) -> bool:
    """Whether the system has the month in full: «Дт-Кт» counts it and it has sales — else its P&L would be partial."""
    from finance_saber.production.models import ProductShipment
    from finance_saber.settlements import dtkt
    from finance_saber.settlements.models import DtKtRow

    first = dtkt.start_month(list(DtKtRow.objects.filter(is_active=True)))
    start, end = month_span(month)
    return (
        first is not None
        and first <= start
        and ProductShipment.objects.posted().filter(date__range=(start, end)).exists()
    )


def build(month: datetime.date, with_previous: bool = True) -> Statement:
    """The month's P&L; ``with_previous``: beside the previous month's — the system's when it has that month in
    full, else the workbook's own previous-month columns (loaded with this month's «ОФР»)."""
    from django.urls import reverse

    from . import balance_sheet, expenses, sales
    from .models import BalanceInput, BalanceWorkbook, ReportLine, Section

    month = month.replace(day=1)
    start, end = month_span(month)
    detail_url = reverse("reporting:expense_detail")
    report = expenses.build(start, end)
    sold = sales.build(month)
    charges = dtkt_charges(month)
    register = balance_sheet.fixed_assets(month)  # the «ОС» register's depreciation, else typed on the balance sheet
    depreciation = register["110"] if register else (
        BalanceInput.objects.filter(month=month, code="110").values_list("amount", flat=True).first() or ZERO
    )  # fmt: skip
    blocks = {block.section: block for block in report.expenses + report.income}

    def parts_of(section: str, only: str | None = None) -> list:
        found = []
        block = blocks.get(section)
        rows = {row.line.pk: row for row in block.rows if row.line is not None} if block else {}
        for report_line in ReportLine.objects.filter(section=section).order_by("position", "name"):
            if only and report_line.name != only:
                continue
            row = rows.get(report_line.pk)
            part = Part(report_line.name, url=f"{detail_url}?month={month:%Y-%m}&line={report_line.pk}")
            if row is not None:
                bank = row.cells["bank"].usd
                part.paid = row.cells["cash"].usd + (bank * VAT_SHARE if report_line.with_vat else bank)
                typed = row.cells["other"].usd
            else:
                typed = ZERO
            if typed:
                part.charged, part.source = typed, "typed"
            elif report_line.name == DEPRECIATION and depreciation:
                part.charged, part.source = depreciation, "register" if register else "balance"
            elif report_line.name == FX and charges.get(FX):
                part.rows = charges[FX]
                part.charged, part.source = sum((amount for _row, amount in part.rows), ZERO), "dtkt"
            elif charges.get(report_line.pk):
                part.rows = charges[report_line.pk]
                part.charged, part.source = sum((amount for _row, amount in part.rows), ZERO), "dtkt"
            part.rows = [(row, amount) for row, amount in part.rows if abs(amount) >= Decimal("0.005")]
            if part.total:
                found.append(part)
        if block is not None and section != Section.PRODUCTION:
            for row in block.rows:
                if row.line is None and row.total:  # not linked to a line yet
                    found.append(Part(row.label, paid=row.total, url=f"{detail_url}?month={month:%Y-%m}&line="))
        return found

    values, details = {}, {}
    sales_url = f"{reverse('reporting:sales')}?month={month:%Y-%m}"
    values["10"] = sold.total.revenue_vat or ZERO
    details["10"] = [
        Part(org.label, paid=org.figures.revenue_vat or ZERO, url=sales_url,
             note=f"{org.figures.units:,} шт.".replace(",", " "))
        for org in sold.organisations if org.figures.units or org.figures.revenue_vat
    ]  # fmt: skip
    production = parts_of(Section.PRODUCTION)
    by_product = f"{sales_url}&by=products"
    details["20"] = [
        Part(item.product.name, paid=item.figures.cost, url=by_product,
             note=f"{item.figures.units:,} шт. × {item.figures.unit_cost or ZERO:.4f} $".replace(",", " "))
        for item in sold.products if item.figures.cost or item.figures.units
    ] + production  # fmt: skip
    listed = sum((part.paid for part in details["20"][: len(details["20"]) - len(production)]), ZERO)
    if abs(sold.total.cost - listed) >= Decimal("0.01"):  # what no product line carries
        details["20"].insert(0, Part("Себестоимость проданного (по средней цене месяца)", paid=sold.total.cost - listed,
                                     url=by_product))  # fmt: skip
    values["20"] = sum((part.total for part in details["20"]), ZERO)
    for code, section in (("50", Section.SELLING), ("60", Section.ADMIN), ("70", Section.OTHER),
                          ("80", Section.OTHER_INCOME), ("160", Section.TAX)):  # fmt: skip
        details[code] = parts_of(section)
        values[code] = sum((part.total for part in details[code]), ZERO)
    for code, name in (("110", FX), ("120", "Финансовые потери"), ("130", "Транзитные расходы"),
                       ("140", "Прочие потери")):  # fmt: skip
        details[code] = parts_of(Section.FINANCIAL, only=name)
        values[code] = sum((part.total for part in details[code]), ZERO)
    equity = next((block for block in report.balance if block.section == Section.EQUITY), None)
    values["210"] = sum((row.outflow - row.inflow for row in equity.rows), ZERO) if equity else ZERO
    details["210"] = [
        Part(row.label, paid=row.outflow - row.inflow,
             url=f"{detail_url}?month={month:%Y-%m}&line={row.line.pk if row.line else ''}")
        for row in (equity.rows if equity else []) if row.outflow or row.inflow
    ]  # fmt: skip
    previous_end = start - datetime.timedelta(days=1)
    values["220"] = balance_sheet.figures_at(previous_end).get("650", ZERO)
    details["220"] = [Part(f"Баланс, строка 650 на {previous_end:%d.%m.%Y}", paid=values["220"],
                           url=f"{reverse('reporting:balance_sheet')}?month={previous_end:%Y-%m}")]  # fmt: skip
    for code, _label, how in LINES:
        if isinstance(how, tuple):
            values[code] = sum((sign * values.get(other, ZERO) for sign, other in how), ZERO)
    for code, parts in details.items():
        for part in parts:
            part.source_url = part.source_link(month, code)
    stored = {line.code: line for line in BalanceWorkbook.objects.filter(form="pnl", month=month)}
    lines = [Line(code, label, values.get(code, ZERO), details.get(code, []),
                  stored[code].end if code in stored else None) for code, label, _how in LINES]  # fmt: skip
    balance_owed = balance_sheet.figures_at(end).get("650")
    statement = Statement(month=month, lines=lines, rate=sold.rate, balance_owed=balance_owed,
                          unassigned=sorted(charges.get(UNASSIGNED, []), key=lambda pair: -pair[1]))  # fmt: skip
    previous = (start - datetime.timedelta(days=1)).replace(day=1)
    for line in lines:
        line.url, line.previous_url = line.link(month), line.link(previous)
        if line.code == "210" and len(line.parts) == 1:  # the founders' line: its operations, not the expenses
            line.url = line.parts[0].url
    if with_previous:
        statement.previous_month = previous
        if counted(previous):
            before = build(previous, with_previous=False).by_code
            for line in lines:
                line.previous = before[line.code].amount
            statement.previous_from = "system"
        elif any(item.start is not None for item in stored.values()):
            for line in lines:
                item = stored.get(line.code)
                line.previous = item.start if item is not None else None
            statement.previous_from = "workbook"
    return statement


def load_workbook(book, month: datetime.date) -> int:
    """Keep the workbook's «ОФР» for ``month``: each line's figure (its income or its expense column) — and, as
    ``start``, the same line of «За соответствующий период прошлого месяца» (the previous month, as the workbook
    has it)."""
    from .models import BalanceWorkbook

    name = next((title for title in book.sheetnames if title.strip().casefold() == "офр"), None)
    if name is None:
        return 0

    def figure(cells):
        value = next((cell for cell in cells if isinstance(cell, (int, float))), None)
        return None if value is None else Decimal(str(value)).quantize(Decimal("0.01"))

    found = {}
    for row in book[name].iter_rows(values_only=True):
        if len(row) < 5 or not isinstance(row[2], (int, float)):
            continue
        code = str(int(row[2]))
        current = figure(row[3:5])  # «За отчетный период»: income, expense
        previous = figure(row[5:7]) if len(row) > 6 else None  # «…прошлого месяца»: income, expense
        if current is not None and code not in found:  # the first table only
            found[code] = (current, previous)
    BalanceWorkbook.objects.filter(form="pnl", month=month).delete()
    BalanceWorkbook.objects.bulk_create(
        BalanceWorkbook(form="pnl", month=month, code=code, end=current, start=previous)
        for code, (current, previous) in found.items()
    )
    return len(found)
