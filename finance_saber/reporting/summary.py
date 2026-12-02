"""«Свод по критериям» — the workbook's «Свод»: the company month by month, as the director reads it — production and
sales (local and export), net revenue and gross profit, salaries, the period's expenses, financial costs and taxes,
net profit, what was handed to the founders and what is owed to them; with the average price, the expenses per unit
and the margin per unit worked out from them.

A month the system has in full (pnl.counted) comes from what it keeps — «Остатки в USD» (production), «Продажа»
(units, revenue, export) and the P&L — each figure a link to its page. The months before the system come from the
workbook's own «Свод», loaded once (kept as ComparisonFigure, section ``svod``). The worked-out columns are worked out
the same way for both, so a month reads the same wherever it comes from.
"""

import datetime
from dataclasses import dataclass, field
from decimal import Decimal

from django.utils.translation import gettext_lazy as _

from .expenses import month_span

ZERO = Decimal(0)
SECTION = "svod"

# (key, the workbook's column, label, group, kind): kind "units" (pieces), "money" (USD), "rate" (USD per unit), or
# "stock" (a balance at the month's end: a year shows its last month, not a sum).
COLUMNS = [
    ("production", "E", _("Production"), "volume", "units"),
    ("sales_local", "F", _("Sold, local"), "volume", "units"),
    ("sales_export", "G", _("Sold, export"), "volume", "units"),
    ("revenue_local", "H", _("Revenue, local"), "revenue", "money"),
    ("revenue_export", "I", _("Revenue, export"), "revenue", "money"),
    ("price_local", "", _("Average price"), "revenue", "rate"),
    ("gross", "J", _("Gross profit"), "profit", "money"),
    ("gross_export", "K", _("of it export"), "profit", "money"),
    ("other_income", "O", _("Other income"), "profit", "money"),
    ("salary", "M", _("Salaries"), "expenses", "money"),
    ("period_expenses", "P", _("Period expenses"), "expenses", "money"),
    ("financial", "Q", _("Financial costs"), "expenses", "money"),
    ("taxes", "R", _("Taxes (with VAT)"), "expenses", "money"),
    ("per_unit", "", _("Expenses per unit"), "expenses", "rate"),
    ("net", "", _("Net profit"), "result", "money"),
    ("margin_unit", "", _("Margin per unit"), "result", "rate"),
    ("paid_out", "V", _("Handed to the founders"), "result", "money"),
    ("owed", "W", _("Owed to the founders"), "result", "stock"),
]
GROUPS = [
    ("volume", _("Volume, units")),
    ("revenue", _("Net revenue")),
    ("profit", _("Profit")),
    ("expenses", _("Expenses")),
    ("result", _("Result")),
]
GROWTH = {"production", "sales_local", "revenue_local", "gross", "net"}
BASE = [key for key, letter, _label, _group, _kind in COLUMNS if letter]
KIND = {key: kind for key, _letter, _label, _group, kind in COLUMNS}


def derive(values: dict) -> dict:
    """The worked-out columns, as the workbook works them out (S, T, AB, AF), from the base ones."""
    get = lambda key: values.get(key) or ZERO  # noqa: E731
    units = get("sales_local")
    spent = get("period_expenses") + get("financial") + get("taxes") - get("other_income")
    net = (
        get("gross")
        + get("gross_export")
        + get("other_income")
        - get("period_expenses")
        - get("financial")
        - get("taxes")
    )
    return {
        **values,
        "net": net,
        "per_unit": spent / units if units else None,
        "price_local": get("revenue_local") / units if units else None,
        "margin_unit": (net - get("gross_export")) / units if units else None,
    }


@dataclass
class Month:
    month: datetime.date
    source: str  # "system" or "workbook"
    values: dict
    urls: dict = field(default_factory=dict)
    built_at: datetime.datetime | None = None  # a system month: when its figures were worked out

    @property
    def cells(self) -> list:
        return [(key, self.values.get(key), self.urls.get(key, ""), KIND[key]) for key, *_rest in COLUMNS]


@dataclass
class Year:
    year: int
    months: list  # Month, oldest first
    values: dict = field(default_factory=dict)
    previous: dict | None = None  # the year before, over the same months
    current: bool = False

    @property
    def cells(self) -> list:
        """(key, value, its growth to the year before, kind) — the growth for the flows that matter most."""
        return [(key, self.values.get(key), self.growth(key) if key in GROWTH else None, KIND[key])
                for key, *_rest in COLUMNS]  # fmt: skip

    def growth(self, key: str) -> Decimal | None:
        """Per cent to the year before, over the same months."""
        if not self.previous:
            return None
        before, now = self.previous.get(key), self.values.get(key)
        if not before or now is None:
            return None
        return (now - before) / abs(before) * 100


def _total(months: list) -> dict:
    """A run of months together: the sums, the last month's balances, and the worked-out columns again."""
    if not months:
        return {}
    values = {}
    for key in BASE:
        if KIND[key] == "stock":
            values[key] = months[-1].values.get(key)
        else:
            values[key] = sum((month.values.get(key) or ZERO for month in months), ZERO)
    return derive(values)


def system_month(month: datetime.date) -> Month:
    """The month from the system: «Остатки в USD», «Продажа» and the P&L."""
    from django.urls import reverse

    from . import pnl, sales, stock_zone

    statement = pnl.build(month, with_previous=False)
    lines = statement.by_code
    sold = sales.build(month)
    zone = stock_zone.build(month)
    total = sold.total
    export_revenue = total.export_usd or ZERO
    export_gross = export_revenue - (total.export_cost or ZERO)
    salary = sum((part.total for part in lines["60"].parts if part.label == "Зарплата"), ZERO)
    values = derive({
        "production": Decimal(sum((line.income.quantity for line in zone.goods.lines), ZERO)),
        "sales_local": Decimal(total.units - total.export_units),
        "sales_export": Decimal(total.export_units),
        "revenue_local": lines["10"].amount - export_revenue,
        "revenue_export": export_revenue,
        "gross": lines["30"].amount - export_gross,
        "gross_export": export_gross,
        "other_income": lines["80"].amount,
        "salary": salary,
        "period_expenses": lines["40"].amount,
        "financial": lines["100"].amount,
        "taxes": lines["160"].amount,
        "paid_out": lines["210"].amount,
        "owed": lines["230"].amount,
    })  # fmt: skip
    tag = f"?month={month:%Y-%m}"
    pnl_url = reverse("reporting:profit_and_loss") + tag
    sales_url = reverse("reporting:sales") + tag

    def line(code):
        return f"{pnl_url}&open={code}#line-{code}"

    salary_part = next((part for part in lines["60"].parts if part.label == "Зарплата"), None)
    urls = {
        "production": reverse("reporting:stock_zone") + tag + "#sz-products",
        "sales_local": sales_url + "&by=products", "sales_export": sales_url + "&by=products",
        "revenue_local": sales_url, "revenue_export": sales_url, "price_local": sales_url,
        "gross": pnl_url, "gross_export": sales_url, "other_income": line("80"),
        "salary": salary_part.source_url if salary_part else line("60"), "period_expenses": line("40"),
        "financial": line("100"), "taxes": line("160"), "per_unit": pnl_url, "net": pnl_url,
        "margin_unit": pnl_url, "paid_out": line("210"), "owed": reverse("reporting:balance_sheet") + tag,
    }  # fmt: skip
    return Month(month, "system", values, urls)


FRESH = datetime.timedelta(hours=1)  # an open month's snapshot is worked out again when this old


def cached_month(month: datetime.date, refresh: bool = False) -> Month:
    """The system's month, from its snapshot when it is still good — a closed month's always, an open month's for an
    hour — else worked out (system_month) and kept."""
    from django.utils import timezone

    from finance_saber.production import periods

    from .models import SummarySnapshot

    snapshot = SummarySnapshot.objects.filter(month=month).first()
    closed = periods.is_closed(month_span(month)[1])
    if snapshot is not None and not (refresh and not closed):
        if closed or timezone.now() - snapshot.built_at < FRESH:
            values = {key: None if value is None else Decimal(value) for key, value in snapshot.values.items()}
            return Month(month, "system", values, dict(snapshot.urls), built_at=snapshot.built_at)
    fresh = system_month(month)
    kept = {key: None if value is None else str(value) for key, value in fresh.values.items()}
    defaults = {"values": kept, "urls": fresh.urls}
    snapshot, _created = SummarySnapshot.objects.update_or_create(month=month, defaults=defaults)
    fresh.built_at = snapshot.built_at
    return fresh


def build(first: datetime.date, last: datetime.date, refresh: bool = False) -> list[Year]:
    """The months from ``first`` to ``last`` (those with figures), by year — the newest year first."""
    from django.utils import timezone

    from finance_saber.core.memo import request_memo

    from . import pnl
    from .comparison import months_between
    from .models import ComparisonFigure

    stored = {}
    for figure in ComparisonFigure.objects.filter(section=SECTION, month__range=(first, last)):
        stored.setdefault(figure.month, {})[figure.label] = figure.value
    months = []
    with request_memo():
        for month in months_between(first, last):
            if pnl.counted(month):
                months.append(cached_month(month, refresh))
            elif month in stored:
                months.append(Month(month, "workbook", derive({key: stored[month].get(key) for key in BASE})))
    by_year = {}
    for month in months:
        by_year.setdefault(month.month.year, []).append(month)
    this_year = timezone.localdate().year
    years = []
    for year, items in sorted(by_year.items(), reverse=True):
        same = {(month.month.month) for month in items}
        before = [month for month in by_year.get(year - 1, []) if month.month.month in same]
        years.append(Year(year, items, _total(items), _total(before) if before else None, year == this_year))
    return years


def headline(years: list[Year]) -> dict:
    """The latest month beside the one before it, and the best month of revenue and of net profit."""
    from django.utils import timezone

    months = [month for year in reversed(years) for month in year.months]
    current = timezone.localdate().replace(day=1)
    over = [month for month in months if month.month < current]  # the month in progress isn't a result yet
    months = over or months
    if not months:
        return {}
    last = months[-1]
    before = months[-2] if len(months) > 1 else None
    best_revenue = max(months, key=lambda month: (month.values.get("revenue_local") or ZERO)
                       + (month.values.get("revenue_export") or ZERO))  # fmt: skip
    best_net = max(months, key=lambda month: month.values.get("net") or ZERO)
    return {"last": last, "before": before, "best_revenue": best_revenue, "best_net": best_net, "count": len(months)}


class SummaryError(ValueError):
    pass


def load_workbook(file) -> int:
    """Keep the months of the workbook's «Свод» (one row a month: column D its date, then the base columns).
    Returns the months kept; each replaces what was kept for it."""
    import openpyxl
    from django.db import transaction
    from openpyxl.utils import column_index_from_string

    from .models import ComparisonFigure

    try:
        book = openpyxl.load_workbook(file, read_only=True, data_only=True)
    except Exception as error:  # not a readable .xlsx
        raise SummaryError("The file is not a readable .xlsx workbook.") from error
    name = next((title for title in book.sheetnames if title.strip().casefold() == "свод"), None)
    if name is None:
        raise SummaryError("The workbook has no «Свод» sheet.")
    columns = {key: column_index_from_string(letter) - 1 for key, letter, *_rest in COLUMNS if letter}
    figures = []
    for position, row in enumerate(book[name].iter_rows(values_only=True), start=1):
        row = list(row)
        when = row[3] if len(row) > 3 else None
        if not isinstance(when, datetime.datetime | datetime.date):
            continue
        month = datetime.date(when.year, when.month, 1)
        values = {}
        for key, index in columns.items():
            value = row[index] if index < len(row) else None
            if isinstance(value, int | float) and not isinstance(value, bool):
                values[key] = Decimal(str(value))
        if not any(values.get(key) for key in ("production", "sales_local", "revenue_local")):
            continue  # a month to come: the sheet carries only the founders' balance into it
        figures.extend(ComparisonFigure(month=month, section=SECTION, label=key, position=position, value=value)
                       for key, value in values.items())  # fmt: skip
    months = {figure.month for figure in figures}
    with transaction.atomic():
        ComparisonFigure.objects.filter(section=SECTION, month__in=months).delete()
        ComparisonFigure.objects.bulk_create(figures)
    return len(months)


def first_month() -> datetime.date | None:
    from .models import ComparisonFigure

    figure = ComparisonFigure.objects.filter(section=SECTION).order_by("month").first()
    return figure.month if figure else None


def month_end(month: datetime.date) -> datetime.date:
    return month_span(month)[1]


@dataclass
class Slot:
    """One month of the chosen year on the page: its figures (or none yet) beside the same month a year before."""

    month: datetime.date
    data: Month | None
    previous: Month | None
    share: Decimal = ZERO  # of the year's best revenue, for the bar

    def _value(self, month: Month | None, key: str):
        return None if month is None else month.values.get(key)

    @property
    def revenue(self) -> Decimal | None:
        if self.data is None:
            return None
        return (self.data.values.get("revenue_local") or ZERO) + (self.data.values.get("revenue_export") or ZERO)

    @property
    def revenue_before(self) -> Decimal | None:
        if self.previous is None:
            return None
        return (self.previous.values.get("revenue_local") or ZERO) + (
            self.previous.values.get("revenue_export") or ZERO
        )

    @property
    def growth(self) -> Decimal | None:
        """Revenue to the same month a year before, per cent."""
        if not self.revenue_before or self.revenue is None:
            return None
        return (self.revenue - self.revenue_before) / self.revenue_before * 100

    @property
    def net(self):
        return self._value(self.data, "net")

    @property
    def units(self):
        if self.data is None:
            return None
        return (self.data.values.get("sales_local") or ZERO) + (self.data.values.get("sales_export") or ZERO)

    @property
    def net_margin(self) -> Decimal | None:
        """Net profit ÷ revenue, per cent."""
        return self.net / self.revenue * 100 if self.revenue and self.net is not None else None

    @property
    def groups(self) -> list:
        """The month's figures by group, for its details: [(group label, [(label, value, url, kind, before)])]."""
        if self.data is None:
            return []
        found = []
        for key, label in GROUPS:
            rows = [(column_label, self.data.values.get(column), self.data.urls.get(column, ""), kind,
                     self._value(self.previous, column))
                    for column, _letter, column_label, group, kind in COLUMNS if group == key]  # fmt: skip
            found.append((label, rows))
        return found


def year_view(years: list[Year], chosen: int) -> dict:
    """The chosen year for the page: its twelve months beside the year before, its totals and its best month."""
    by_year = {year.year: year for year in years}
    year = by_year.get(chosen)
    if year is None:
        return {}
    before = by_year.get(chosen - 1)
    own = {month.month.month: month for month in year.months}
    earlier = {month.month.month: month for month in before.months} if before else {}
    slots = [Slot(datetime.date(chosen, number, 1), own.get(number), earlier.get(number)) for number in range(1, 13)]
    best = max((slot.revenue or ZERO for slot in slots), default=ZERO)
    for slot in slots:
        slot.share = (slot.revenue or ZERO) / best if best else ZERO
    filled = [slot for slot in slots if slot.data is not None]
    previous = year.previous or {}

    def figures(values):
        revenue = (values.get("revenue_local") or ZERO) + (values.get("revenue_export") or ZERO)
        gross = (values.get("gross") or ZERO) + (values.get("gross_export") or ZERO)
        units = (values.get("sales_local") or ZERO) + (values.get("sales_export") or ZERO)
        net = values.get("net") or ZERO
        return {"revenue": revenue, "gross": gross, "net": net, "net_margin": net / revenue * 100 if revenue else None,
                "units": units, "production": values.get("production") or ZERO}  # fmt: skip

    now, then = figures(year.values), figures(previous) if previous else {}
    kpis = []
    for key, label, icon, tone, kind in (
        ("revenue", _("Net revenue"), "solar:graph-up-line-duotone", "primary", "money"),
        ("gross", _("Gross profit"), "solar:pie-chart-2-line-duotone", "info", "money"),
        (
            "net",
            _("Net profit"),
            "solar:wallet-money-line-duotone",
            "success" if now["net"] >= 0 else "danger",
            "money",
        ),
        ("net_margin", _("Net margin"), "solar:sale-line-duotone", "warning", "percent"),
        ("units", _("Units sold"), "solar:cart-large-2-line-duotone", "primary", "units"),
        ("production", _("Production"), "solar:bottle-line-duotone", "info", "units"),
    ):
        value, before_value = now.get(key), then.get(key) if then else None
        if before_value is None or value is None:
            growth = None
        elif kind == "percent":
            growth = value - before_value
        else:
            growth = (value - before_value) / abs(before_value) * 100 if before_value else None
        kpis.append({"label": label, "value": value, "growth": growth, "icon": icon, "tone": tone, "kind": kind})
    return {
        "year": year, "before": before, "slots": slots, "kpis": kpis,
        "best": max(filled, key=lambda slot: slot.revenue or ZERO) if filled else None,
        "best_net": max(filled, key=lambda slot: slot.net or ZERO) if filled else None,
        "worst_net": min(filled, key=lambda slot: slot.net or ZERO) if filled else None,
        "chart": {
            "labels": [slot.month.strftime("%m") for slot in slots],
            "revenue": [float(round(slot.revenue)) if slot.revenue is not None else None for slot in slots],
            "before": [None if slot.revenue_before is None else float(round(slot.revenue_before)) for slot in slots],
            "net": [float(round(slot.net)) if slot.net is not None else None for slot in slots],
            "year": chosen, "previous": chosen - 1,
        },
    }  # fmt: skip


def warm(day: datetime.date) -> None:
    """Work out the day's month (and the month before, while it is open) ahead, for the page (the daily timer)."""
    from finance_saber.production import periods

    from . import pnl

    month = day.replace(day=1)
    previous = (month - datetime.timedelta(days=1)).replace(day=1)
    for item in (month, previous):
        if pnl.counted(item) and not periods.is_closed(month_span(item)[1]):
            cached_month(item, refresh=True)


def forget(month: datetime.date) -> None:
    """Drop a month's snapshot (it is closed or reopened): the next look works it out again."""
    from .models import SummarySnapshot

    SummarySnapshot.objects.filter(month__gte=month.replace(day=1)).delete()
