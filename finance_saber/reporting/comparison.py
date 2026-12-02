"""«Сравнительный отчёт», the workbook's «Срав.таб»: month beside month — the turnover, production and sales by
product, revenue and its cost, the production expenses, the gross profit, every expense line and the net profit —
each figure with its second column (per unit, a share of revenue, the liabilities' side).

A month the system has in full (pnl.counted) is worked out from what it keeps: the balance sheet, «Остатки в USD»,
«Продажа», «Отчёт по затратам» and the P&L, each figure a link to the page behind it. The months before it come
from the workbook's own «Срав.таб», loaded once (ComparisonFigure). The workbook's «Расходы» sheet is not needed:
it is «Отчёт по затратам», worked out from «Фин оборот» by the system.
"""

import datetime
import re
from dataclasses import dataclass, field
from decimal import Decimal

from django.utils.translation import gettext_lazy as _

from .expenses import month_span

ZERO = Decimal(0)

# (key, label as in «Срав.таб», what the second column is): "units" — per unit, USD; "share" — of revenue;
# "side" — the liabilities' side; "" — none.
SECTIONS = [
    ("turnover", "Сумма оборота (Актив/Пассив)", "side"),
    ("production", "Объем производство (шт)", "units"),
    ("sales_units", "Объем продажа (шт)", "units"),
    ("revenue", "Выручка от реализации у.е.", ""),
    ("cost", "Себестоимость реализации у.е.", "units"),
    ("production_expenses", "Производственные расходы у.е.", ""),
    ("gross", "Прибыль валовая у.е.", "share"),
    ("other_income", "Прочие доходы", ""),
    ("expenses", "Расходы с прибыли: у.е.", ""),  # the sheet's second column here is per unit sold: left out
    ("selling", "Расходы по реализации", "share"),
    ("admin", "Административные расходы", "share"),
    ("other", "Прочие операционные расходы", "share"),
    ("financial", "Финансовые расходы", "share"),
    ("taxes", "Налоги", "share"),
    ("net", "Чистая прибыль у.е.", "share"),
]
LABELS = {key: label for key, label, _second in SECTIONS}
SECOND = {key: second for key, _label, second in SECTIONS}
QUANTITIES = {"production", "sales_units"}  # counted in units, not dollars
# «Срав.таб» rows that are neither a section nor a line of one.
SKIPPED = {"разница", "расходы сырья у.е.", "чистая прибыль за шт", "сравнительный отчет"}


def _key(label: str) -> str:
    """A name as rows are matched: case, spaces and «ё» aside (the workbook's and the system's spell them apart)."""
    return re.sub(r"\s+", " ", (label or "").replace("ё", "е").replace("Ё", "Е")).strip().casefold()


@dataclass
class Cell:
    value: Decimal | None = None
    second: Decimal | None = None
    url: str = ""

    @property
    def percent(self) -> Decimal | None:
        return None if self.second is None else self.second * 100


@dataclass
class Row:
    section: str
    label: str  # "" for the section's own total
    cells: dict = field(default_factory=dict)  # {month: Cell}
    series: list = field(default_factory=list)  # the cells in the report's months' order (None: no figure)
    children: int = 0  # a section's total: how many lines it opens into

    @property
    def total(self) -> bool:
        return not self.label

    @property
    def title(self) -> str:
        return LABELS[self.section] if self.total else self.label

    @property
    def second(self) -> str:
        return SECOND[self.section] if self.total or self.section in ("production", "sales_units", "cost") else ""

    @property
    def url(self) -> str:
        """The line's name as a link: the source of its last month that has one."""
        return next((cell.url for cell in reversed(self.series) if cell is not None and cell.url), "")

    @property
    def quantity(self) -> bool:
        return self.section in QUANTITIES

    @property
    def empty(self) -> bool:
        return all(not cell.value for cell in self.cells.values())

    @property
    def spark(self) -> str:
        """The trend of a section's total as SVG polyline points (100 × 28), "" with fewer than two months."""
        values = [cell.value for cell in self.series if cell is not None and cell.value is not None]
        if len(values) < 2:
            return ""
        low, high = min(values), max(values)
        span = (high - low) or Decimal(1)
        step = Decimal(100) / (len(values) - 1)
        return " ".join(
            f"{step * index:.1f},{26 - (value - low) / span * 24:.1f}" for index, value in enumerate(values)
        )

    @property
    def rising(self) -> bool | None:
        """Whether the last month is above the one before it (None: not two months)."""
        values = [cell.value for cell in self.series if cell is not None and cell.value is not None]
        return None if len(values) < 2 else values[-1] >= values[-2]


@dataclass
class Kpi:
    label: str
    value: Decimal | None
    previous: Decimal | None = None
    percent: bool = False  # a share (shown as %), not dollars
    good_when_up: bool = True
    absolute: bool = False  # its change in dollars (a profit that may cross zero), not per cent

    @property
    def value_percent(self) -> Decimal | None:
        return None if self.value is None else self.value * 100

    @property
    def change(self) -> Decimal | None:
        if self.value is None or self.previous is None:
            return None
        return self.value - self.previous

    @property
    def change_display(self) -> Decimal | None:
        """The change as shown: percentage points for a share, else per cent of the previous month."""
        if self.change is None:
            return None
        if self.percent:
            return self.change * 100
        if self.absolute:
            return self.change
        return self.change / abs(self.previous) * 100 if self.previous else None

    @property
    def good(self) -> bool:
        return (self.change or ZERO) >= 0 if self.good_when_up else (self.change or ZERO) <= 0


@dataclass
class Report:
    months: list  # the months shown (those with figures), oldest first
    rows: list
    sources: dict  # {month: "system" | "workbook"}
    asked: list = field(default_factory=list)  # every month asked for, figures or not
    current: datetime.date | None = None  # the month in progress: the headline figures take the one before it

    @property
    def kpi_index(self) -> int | None:
        """The month the headline figures are of: the last one shown that is over (else the last one)."""
        if not self.months:
            return None
        over = [index for index, month in enumerate(self.months) if month != self.current]
        return over[-1] if over else len(self.months) - 1

    @property
    def kpi_month(self) -> datetime.date | None:
        return None if self.kpi_index is None else self.months[self.kpi_index]

    @property
    def source_list(self) -> list:
        return [(month, self.sources.get(month, "")) for month in self.months]

    @property
    def missing(self) -> list:
        """The months asked for that have no figures, neither the system's nor the workbook's."""
        return [month for month in self.asked if month not in self.months]

    def _total(self, section: str, index: int) -> Cell | None:
        row = next((row for row in self.rows if row.section == section and row.total), None)
        return row.series[index] if row is not None and 0 <= index < len(row.series) else None

    @property
    def kpis(self) -> list[Kpi]:
        """The last month's headline figures beside the month before it."""
        if not self.months:
            return []

        def value(section, index, second=False):
            cell = self._total(section, index)
            if cell is None:
                return None
            return cell.second if second else cell.value

        last = self.kpi_index
        before = last - 1 if last > 0 else None

        def pair(section, second=False):
            return value(section, last, second), value(section, before, second) if before is not None else None

        revenue, gross_share, spent, net = pair("revenue"), pair("gross", True), pair("expenses"), pair("net")
        return [
            Kpi(_("Revenue"), *revenue),
            Kpi(_("Gross margin"), *gross_share, percent=True),
            Kpi(_("Expenses from profit"), *spent, good_when_up=False),
            Kpi(_("Net profit"), *net, absolute=True),
        ]


def _share(part, whole) -> Decimal | None:
    return part / whole if whole else None


def system_month(month: datetime.date) -> list[tuple[str, str, Cell]]:
    """The month's figures from the system: [(section, label, Cell)] in order, "" the section's total."""
    from django.urls import reverse
    from django.utils import timezone

    from . import balance_sheet, pnl, sales, stock_zone

    start, end = month_span(month)
    statement = pnl.build(month, with_previous=False)
    lines = statement.by_code
    sold = sales.build(month)
    zone = stock_zone.build(month)
    balance = balance_sheet.figures_at(min(end, timezone.localdate()))
    tag = f"?month={month:%Y-%m}"
    by_products = f"{reverse('reporting:sales')}{tag}&by=products"
    pnl_url = f"{reverse('reporting:profit_and_loss')}{tag}"
    detail = reverse("reporting:expense_detail")
    found = []

    def add(section, label, value, second=None, url=""):
        found.append((section, label, Cell(value, second, url)))

    add("turnover", "", balance.get("430"), balance.get("750"), f"{reverse('reporting:balance_sheet')}{tag}")
    stock_url = f"{reverse('reporting:stock_zone')}{tag}#sz-products"
    made = [line for line in zone.goods.lines if line.income.quantity]
    units = sum((line.income.quantity for line in made), ZERO)
    add("production", "", units, _share(sum((line.income.usd for line in made), ZERO), units), stock_url)
    for line in made:
        add("production", line.item.name, line.income.quantity, line.income.price, stock_url)
    products = [item for item in sold.products if item.figures.units or item.figures.revenue_vat]
    total = sold.total
    add("sales_units", "", Decimal(total.units), _share(total.revenue_vat or ZERO, total.units), by_products)
    for item in products:
        figures = item.figures
        add("sales_units", item.product.name, Decimal(figures.units), _share(figures.revenue_vat or ZERO,
                                                                            figures.units), by_products)  # fmt: skip
    add("revenue", "", lines["10"].amount, None, by_products)
    for item in products:
        add("revenue", item.product.name, item.figures.revenue_vat or ZERO, None, by_products)
    add("cost", "", total.cost, _share(total.cost, total.units), by_products)
    for item in products:
        add("cost", item.product.name, item.figures.cost, item.figures.unit_cost, by_products)

    def source(part, code: str) -> str:
        """Where a line's amount comes from: the operations, its «Дт-Кт» row (the payroll's salaries), the register…"""
        return part.source_url or part.url or opened(code)

    def opened(code: str) -> str:
        return f"{pnl_url}&open={code}#line-{code}"

    production = [part for part in lines["20"].parts if part.url.startswith(detail)]
    add("production_expenses", "", sum((part.total for part in production), ZERO), None, opened("20"))
    for part in production:
        add("production_expenses", part.label, part.total, None, source(part, "20"))
    add("gross", "", lines["30"].amount, _share(lines["30"].amount, lines["10"].amount), pnl_url)
    add("other_income", "", lines["80"].amount, None, opened("80"))
    for part in lines["80"].parts:
        add("other_income", part.label, part.total, None, source(part, "80"))
    spent = sum((lines[code].amount for code in ("50", "60", "70", "100", "160")), ZERO)
    add("expenses", "", spent, None, pnl_url)
    for section, codes in (("selling", ("50",)), ("admin", ("60",)), ("other", ("70",)),
                           ("financial", ("110", "120", "130", "140")), ("taxes", ("160",))):  # fmt: skip
        add(section, "", sum((lines[code].amount for code in codes), ZERO), None, opened(codes[0]))
        for code in codes:
            for part in lines[code].parts:
                add(section, part.label, part.total, None, source(part, code))
    add("net", "", lines["200"].amount, _share(lines["200"].amount, lines["10"].amount), pnl_url)
    revenue = lines["10"].amount
    for section, label, cell in found:  # an expense section's total: its share of revenue, as «Срав.таб»
        if not label and SECOND[section] == "share" and cell.second is None:
            cell.second = _share(cell.value or ZERO, revenue)
    return found


def build(months: list[datetime.date]) -> Report:
    """The months side by side, oldest first: the system's where it has them in full, else the workbook's."""
    from finance_saber.core.memo import request_memo

    from . import pnl
    from .models import ComparisonFigure

    rows: dict[tuple, Row] = {}
    order: dict[str, list] = {key: [] for key, _label, _second in SECTIONS}
    sources = {}

    def row(section: str, label: str) -> Row:
        key = (section, _key(label))
        if key not in rows:
            rows[key] = Row(section, label)
            if label:
                order[section].append(key)
        return rows[key]

    for key, _label, _second in SECTIONS:
        row(key, "")
    stored = {}
    for figure in ComparisonFigure.objects.filter(month__in=months, section__in=order):  # not «Свод»'s (summary.py)
        stored.setdefault(figure.month, []).append(figure)
    with request_memo():
        for month in months:
            if pnl.counted(month):
                sources[month] = "system"
                for section, label, cell in system_month(month):
                    row(section, label).cells[month] = cell
            elif month in stored:
                sources[month] = "workbook"
                for figure in stored[month]:
                    row(figure.section, figure.label).cells[month] = Cell(figure.value, figure.second)
            else:
                sources[month] = ""
    shown = [month for month in months if sources[month]]
    ordered = []
    for key, _label, _second in SECTIONS:
        total = rows[(key, "")]
        children = [
            rows[child]
            for child in order[key]
            if any(rows[child].cells.get(month) and rows[child].cells[month].value for month in shown)
        ]
        total.children = len(children)
        ordered.append(total)
        ordered.extend(children)
    for line in ordered:
        line.series = [line.cells.get(month) for month in shown]
    from django.utils import timezone

    return Report(months=shown, rows=ordered, sources={month: sources[month] for month in shown}, asked=months,
                  current=timezone.localdate().replace(day=1))  # fmt: skip


def months_between(first: datetime.date, last: datetime.date) -> list[datetime.date]:
    months, month = [], first.replace(day=1)
    while month <= last:
        months.append(month)
        month = (month + datetime.timedelta(days=32)).replace(day=1)
    return months


class ComparisonError(ValueError):
    pass


def load_workbook(file) -> int:
    """Keep the months of the workbook's «Срав.таб» (row 4: a month's date over its two columns; column C: the
    names — a section's heading, then its lines). Returns the months kept; each replaces what was kept for it."""
    import openpyxl
    from django.db import transaction

    from .models import ComparisonFigure

    try:
        book = openpyxl.load_workbook(file, read_only=True, data_only=True)
    except Exception as error:  # not a readable .xlsx
        raise ComparisonError("The file is not a readable .xlsx workbook.") from error
    name = next((title for title in book.sheetnames if _key(title) in ("срав.таб", "срав таб")), None)
    if name is None:
        raise ComparisonError("The workbook has no «Срав.таб» sheet.")
    table = [list(row) for row in book[name].iter_rows(values_only=True)]
    if len(table) < 5:
        raise ComparisonError("«Срав.таб» is empty.")
    columns = {}  # {column index: month}
    for index, value in enumerate(table[3]):
        if isinstance(value, datetime.datetime | datetime.date) and index >= 4:
            month = datetime.date(value.year, value.month, 1)
            columns.setdefault(month, index)
    headings = {_key(label): key for key, label, _second in SECTIONS}

    def number(value):
        return Decimal(str(value)) if isinstance(value, int | float) and not isinstance(value, bool) else None

    figures = []
    section = None
    for position, cells in enumerate(table[4:], start=5):
        label = cells[2] if len(cells) > 2 else None
        if not isinstance(label, str) or not label.strip() or _key(label) in SKIPPED:
            continue
        if _key(label) in headings:
            section, line = headings[_key(label)], ""
        elif section is None or section in ("gross", "other_income", "net", "expenses", "turnover"):
            continue  # a line under a heading that has none
        else:
            line = label.strip()
        for month, index in columns.items():
            value = number(cells[index]) if index < len(cells) else None
            second = number(cells[index + 1]) if index + 1 < len(cells) else None
            if value is None and second is None:
                continue
            figures.append(ComparisonFigure(month=month, section=section, label=line[:255], position=position,
                                            value=value, second=second))  # fmt: skip
    months = {figure.month for figure in figures}
    unique = {}
    for figure in figures:  # a name twice in a section (the sheet repeats a few): its figures added up
        key = (figure.month, figure.section, figure.label)
        if key in unique:
            kept = unique[key]
            kept.value = (kept.value or ZERO) + (figure.value or ZERO)
        else:
            unique[key] = figure
    with transaction.atomic():
        ComparisonFigure.objects.filter(month__in=months, section__in=[key for key, _l, _s in SECTIONS]).delete()
        ComparisonFigure.objects.bulk_create(unique.values())
    return len(months)
