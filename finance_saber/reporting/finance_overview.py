"""The finance dashboard («Обзор» in Finance): a month at a glance, in USD — the headline figures of the P&L and the
balance sheet beside the month before, a year's trend of revenue and profit, where the money is, what the month was
spent on, and what needs attention before the month can be closed. Every figure links to the page it comes from.

Nothing is worked out here that the reports don't: it reads the P&L (pnl.py), the balance sheet (balance_sheet.py),
the daily snapshots (daily.py) and, for the months before the system, the workbook's «Срав.таб» (comparison.py).
"""

import datetime
from dataclasses import dataclass, field
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from .expenses import month_span

ZERO = Decimal(0)
TREND_MONTHS = 12


@dataclass
class Tile:
    label: str
    value: Decimal | None
    previous: Decimal | None = None
    href: str = ""
    icon: str = "solar:chart-line-duotone"
    tone: str = "primary"
    percent: bool = False  # a share of revenue, shown as %
    good_when_up: bool = True
    absolute: bool = False  # its change in dollars (a profit that may cross zero), not per cent
    note: str = ""
    history: list = field(default_factory=list)  # the months before it and itself, for the sparkline

    @property
    def spark(self) -> str:
        """SVG polyline points (100 × 30) of its history, "" with fewer than two months."""
        values = [float(value) for value in self.history if value is not None]
        if len(values) < 2:
            return ""
        low, high = min(values), max(values)
        span = (high - low) or 1.0
        step = 100 / (len(values) - 1)
        return " ".join(
            f"{step * index:.1f},{28 - (value - low) / span * 26:.1f}" for index, value in enumerate(values)
        )

    @property
    def spark_area(self) -> str:
        points = self.spark
        return f"0,30 {points} 100,30" if points else ""

    @property
    def change(self) -> Decimal | None:
        if self.value is None or self.previous is None:
            return None
        return self.value - self.previous

    @property
    def change_display(self) -> Decimal | None:
        """Percentage points for a share, else per cent of the previous month (None when it was zero)."""
        change = self.change
        if change is None:
            return None
        if self.percent:
            return change * 100
        if self.absolute:
            return change
        return change / abs(self.previous) * 100 if self.previous else None

    @property
    def good(self) -> bool:
        change = self.change or ZERO
        return change >= 0 if self.good_when_up else change <= 0

    @property
    def shown(self) -> Decimal | None:
        return None if self.value is None else (self.value * 100 if self.percent else self.value)


CUSTOMERS = 6  # customers shown by name; the rest together
PALETTE = ["#5d87ff", "#13deb9", "#ffae1f", "#fa896b", "#7460ee", "#539bff"]
OTHERS_COLOR = "#adb5bd"


@dataclass
class Customer:
    """One customer's month: revenue (with VAT, as the P&L), its share, margin and change to the month before."""

    label: str
    short: str
    revenue: Decimal
    share: Decimal
    units: int
    margin: Decimal | None
    previous: Decimal | None
    color: str
    url: str

    @property
    def change(self) -> Decimal | None:
        """Per cent to the month before (None when it bought nothing then, or the month isn't in the system)."""
        if not self.previous:
            return None
        return (self.revenue - self.previous) / self.previous * 100

    @property
    def name(self) -> str:
        return self.short or self.label


@dataclass
class Ratio:
    """A financial ratio of the month, with what it means and whether it looks healthy."""

    label: str
    value: Decimal | None
    unit: str  # "x", "%", "days"
    hint: str
    status: str = "neutral"  # good, ok, bad, neutral
    href: str = ""


@dataclass
class Overview:
    month: datetime.date
    day: datetime.date  # the figures are at this day's end (the month's end, or today in the current month)
    tiles: list = field(default_factory=list)
    chart: dict = field(default_factory=dict)
    cash: list = field(default_factory=list)  # (label, USD, url)
    expenses: list = field(default_factory=list)  # (label, USD, share of the month's expenses, url)
    attention: list = field(default_factory=list)  # (tone, text, url)
    sheet: object = None
    statement: object = None
    closed: bool = False
    hero: Tile | None = None  # net profit, shown large
    ratios: list = field(default_factory=list)
    bridge: list = field(default_factory=list)  # (label, change, running total after it, kind: total/up/down, url)
    organisations: list = field(default_factory=list)  # (label, USD, share, url)
    customers: list = field(default_factory=list)  # Customer, the largest first; the rest as one
    customer_count: int = 0
    sold_total: Decimal = ZERO

    @property
    def concentration(self) -> dict:
        """How much the month leans on a few customers: the largest one's share, the top three's, and the risk."""
        named = [customer for customer in self.customers if customer.color != OTHERS_COLOR]
        top1 = named[0].share * 100 if named else ZERO
        top3 = sum((customer.share for customer in named[:3]), ZERO) * 100
        risk = "high" if top1 >= 40 else "medium" if top1 >= 25 else "low"
        return {"top1": top1, "top3": top3, "risk": risk, "leader": named[0].name if named else ""}

    products: list = field(default_factory=list)  # (name, revenue, cost, margin %, units, share of the best)

    @property
    def cash_total(self) -> Decimal:
        return sum((amount for _label, amount, _url in self.cash), ZERO)

    @property
    def expenses_total(self) -> Decimal:
        return sum((amount for _label, amount, _share, _url in self.expenses), ZERO)


def _previous(month: datetime.date) -> datetime.date:
    return (month - datetime.timedelta(days=1)).replace(day=1)


def _snapshot(month: datetime.date):
    """The month's last daily snapshot (its end, or the latest day kept), or None."""
    from .models import DailyReport

    start, end = month_span(month)
    return DailyReport.objects.filter(day__range=(start, end)).order_by("-day").first()


def month_figures(month: datetime.date) -> dict | None:
    """{revenue, gross, net} of a month: the system's (its last daily snapshot), else the workbook's «Срав.таб»."""
    report = _snapshot(month)
    if report is not None and report.pnl:
        return {key: Decimal(report.pnl.get(code, "0")) for key, code in (("revenue", "10"), ("gross", "30"),
                                                                             ("net", "200"))}  # fmt: skip
    from .models import ComparisonFigure

    figures = ComparisonFigure.objects.filter(month=month, label="", section__in=("revenue", "gross", "net"))
    found = {figure.section: figure.value for figure in figures}
    if not found:
        return None
    return {key: Decimal(found.get(key) or 0) for key in ("revenue", "gross", "net")}


def _balance_history(month: datetime.date, codes: tuple) -> list:
    """The sum of balance-sheet lines at each of the year's month ends kept by the daily snapshots (None where none)."""
    months = [month]
    for _step in range(TREND_MONTHS - 1):
        months.insert(0, _previous(months[0]))
    found = []
    for item in months:
        report = _snapshot(item)
        found.append(sum((Decimal(report.balance.get(code, "0")) for code in codes), ZERO) if report else None)
    return found


def _trend(month: datetime.date) -> dict:
    months = [month]
    for _step in range(TREND_MONTHS - 1):
        months.insert(0, _previous(months[0]))
    labels, revenue, gross, net, sources = [], [], [], [], []
    for item in months:
        figures = month_figures(item)
        if figures is None:
            continue
        labels.append(item.strftime("%m.%Y"))
        revenue.append(float(round(figures["revenue"])))
        gross.append(float(round(figures["gross"])))
        net.append(float(round(figures["net"])))
        sources.append("system" if _snapshot(item) else "workbook")
    return {"labels": labels, "revenue": revenue, "gross": gross, "net": net, "sources": sources}


def build(month: datetime.date, user) -> Overview:
    from . import balance_sheet, pnl, stock_zone

    month = month.replace(day=1)
    today = timezone.localdate()
    month_end = month_span(month)[1]
    day = min(month_end, today)
    overview = Overview(month=month, day=day)
    overview.statement = statement = pnl.build(month, with_previous=False)
    overview.sheet = sheet = balance_sheet.build(day)
    overview.closed = bool(sheet.closed)
    lines, items = statement.by_code, sheet.items
    previous = _previous(month)
    before = month_figures(previous) or {}
    before_balance = balance_sheet.figures_at(month - datetime.timedelta(days=1))
    tag = f"?month={month:%Y-%m}"
    pnl_url = reverse("reporting:profit_and_loss") + tag
    balance_url = reverse("reporting:balance_sheet") + tag
    revenue = lines["10"].amount

    def share(value, whole):
        return value / whole if whole else None

    overview.tiles = [
        Tile(_("Revenue"), revenue, before.get("revenue"), lines["10"].url or pnl_url, "solar:graph-up-line-duotone"),
        Tile(_("Gross margin"), share(lines["30"].amount, revenue), share(before.get("gross"), before.get("revenue")),
             pnl_url, "solar:pie-chart-2-line-duotone", "info", percent=True),
        Tile(_("Net profit"), lines["200"].amount, before.get("net"), pnl_url, "solar:wallet-money-line-duotone",
             "success" if lines["200"].amount >= 0 else "danger", absolute=True),
        Tile(_("Money on the accounts"), items["330"].end, before_balance.get("330"), balance_url,
             "solar:dollar-minimalistic-line-duotone", "success"),
        Tile(_("Receivables"), items["250"].end + items["260"].end,
             (before_balance.get("250") or ZERO) + (before_balance.get("260") or ZERO),
             reverse("settlements:dtkt") + tag, "solar:hand-money-line-duotone", "warning"),
        Tile(_("Payables"), items["630"].end + items["640"].end,
             (before_balance.get("630") or ZERO) + (before_balance.get("640") or ZERO),
             reverse("settlements:dtkt") + tag, "solar:card-send-line-duotone", "danger", good_when_up=False),
        Tile(_("Stock value"), items["140"].end, before_balance.get("140"), reverse("reporting:stock_zone") + tag,
             "solar:box-line-duotone", "info"),
        Tile(_("Owed to the founders"), items["650"].end, before_balance.get("650"), balance_url,
             "solar:users-group-rounded-line-duotone", "primary", good_when_up=False),
    ]  # fmt: skip
    overview.chart = chart = _trend(month)
    for tile, key in zip(overview.tiles[:3], ("revenue", "gross", "net"), strict=False):
        tile.history = list(chart[key])
    overview.tiles[1].history = [g / r * 100 if r else None for g, r in zip(chart["gross"], chart["revenue"],
                                                                             strict=False)]  # fmt: skip
    for tile, codes in zip(overview.tiles[3:], (("330",), ("250", "260"), ("630", "640"), ("140",), ("650",)),
                           strict=False):  # fmt: skip
        tile.history = _balance_history(month, codes)
    overview.hero = overview.tiles[2]
    days = Decimal((day - month).days + 1)
    cost = lines["20"].amount
    current_liabilities = items["600"].end - items["650"].end  # the founders' account is more equity than debt
    spent_month = sum((lines[code].amount for code in ("40", "100", "160")), ZERO)

    def ratio(value, whole, factor=Decimal(1)):
        return value / whole * factor if whole else None

    current = ratio(items["420"].end, current_liabilities)
    quick = ratio(items["220"].end + items["330"].end, current_liabilities)
    net_margin = ratio(lines["200"].amount, revenue, Decimal(100))
    gross_margin = ratio(lines["30"].amount, revenue, Decimal(100))
    collection = ratio(items["250"].end, revenue, days)
    stock_days = ratio(items["140"].end, cost, days)
    payment = ratio(items["640"].end, cost, days)
    runway = ratio(items["330"].end, spent_month, days)

    def status(value, good, ok, higher_is_better=True):
        if value is None:
            return "neutral"
        if not higher_is_better:
            value, good, ok = -value, -good, -ok
        return "good" if value >= good else "ok" if value >= ok else "bad"

    stock_url = reverse("reporting:stock_zone") + tag
    dtkt_url = reverse("settlements:dtkt") + tag
    overview.ratios = [
        Ratio(_("Current liquidity"), current, "x", _("Current assets ÷ current liabilities (without the founders' "
              "account): above 1.5 — comfortable, below 1 — short."), status(current, 1.5, 1), balance_url),
        Ratio(_("Quick liquidity"), quick, "x", _("Receivables and cash ÷ current liabilities: without selling the "
              "stock. Above 1 — comfortable."), status(quick, 1, 0.7), balance_url),
        Ratio(_("Gross margin"), gross_margin, "%", _("Gross profit ÷ revenue."), status(gross_margin, 45, 30),
              pnl_url),
        Ratio(_("Net margin"), net_margin, "%", _("Net profit ÷ revenue."), status(net_margin, 10, 0), pnl_url),
        Ratio(_("Receivables collected in"), collection, _("days"), _("Customers' and the group's debt ÷ revenue × "
              "days of the month: how many days of sales are not paid yet."), "neutral", dtkt_url),
        Ratio(_("Stock lasts"), stock_days, _("days"), _("Stock ÷ cost of sales × days: how many days of sales the "
              "stock covers."), "neutral", stock_url),
        Ratio(_("Suppliers paid in"), payment, _("days"), _("Debt to raw material suppliers ÷ cost of sales × days."),
              "neutral", dtkt_url),
        Ratio(_("Cash covers"), runway, _("days"), _("Money on the accounts ÷ the month's expenses × days: how long "
              "the money lasts without new income."), status(runway, 30, 10), balance_url),
    ]  # fmt: skip

    # From revenue to net profit, step by step
    running = revenue
    bridge = [(_("Revenue"), revenue, revenue, "total", lines["10"].url or pnl_url)]
    steps = [("20", -1, _("Cost of sales")), ("50", -1, _("Selling")), ("60", -1, _("Administrative")),
             ("70", -1, _("Other operating")), ("80", 1, _("Other income")), ("100", -1, _("Financial")),
             ("160", -1, _("Taxes"))]  # fmt: skip
    for code, sign, label in steps:
        amount = lines[code].amount * sign
        if not amount and code == "80":
            continue
        running += amount
        bridge.append((label, amount, running, "up" if amount >= 0 else "down",
                       f"{pnl_url}&open={code}#line-{code}"))  # fmt: skip
        if code == "20":
            bridge.append((_("Gross profit"), lines["30"].amount, lines["30"].amount, "total", pnl_url))
    bridge.append((_("Net profit"), lines["200"].amount, lines["200"].amount, "total", pnl_url))
    overview.bridge = bridge

    # Who bought, what sold
    from . import sales

    sold = sales.build(month)
    sales_url = reverse("reporting:sales") + tag
    previous_sold = {}
    if pnl.counted(previous):  # the month before, in the system: each customer's change
        previous_sold = {org.key: org.figures.revenue_vat or ZERO for org in sales.build(previous).organisations}
    ranked = sorted((org for org in sold.organisations if org.figures.revenue_vat),
                    key=lambda org: -(org.figures.revenue_vat or ZERO))  # fmt: skip
    total_sold = sum((org.figures.revenue_vat for org in ranked), ZERO)
    customers = []
    for index, org in enumerate(ranked[:CUSTOMERS]):
        amount = org.figures.revenue_vat
        before_amount = previous_sold.get(org.key)
        customers.append(Customer(
            label=org.label, short=org.short or "", revenue=amount, share=share(amount, total_sold) or ZERO,
            units=org.figures.units, margin=org.figures.percent, previous=before_amount,
            color=PALETTE[index % len(PALETTE)], url=sales_url,
        ))  # fmt: skip
    rest = ranked[CUSTOMERS:]
    if rest:
        amount = sum((org.figures.revenue_vat for org in rest), ZERO)
        customers.append(Customer(label=_("Others (%(count)s)") % {"count": len(rest)}, short="", revenue=amount,
                                  share=share(amount, total_sold) or ZERO,
                                  units=sum((org.figures.units for org in rest), 0), margin=None, previous=None,
                                  color=OTHERS_COLOR, url=sales_url))  # fmt: skip
    overview.customers = customers
    overview.customer_count = len(ranked)
    overview.sold_total = total_sold
    overview.organisations = [(c.label, c.revenue, c.share, c.url) for c in customers]
    products = sorted((item for item in sold.products if item.figures.revenue_vat),
                      key=lambda item: -(item.figures.revenue_vat or ZERO))[:8]  # fmt: skip
    best = products[0].figures.revenue_vat if products else ZERO
    overview.products = [(item.product.name, item.figures.revenue_vat, item.figures.cost, item.figures.percent,
                          item.figures.units, share(item.figures.revenue_vat, best))
                         for item in products]  # fmt: skip
    overview.cash = [(item.label, item.end, item.url) for code, item in items.items()
                     if code in ("340", "350", "360", "370", "380") and item.end]  # fmt: skip
    parts = []
    for code in ("50", "60", "70", "110", "120", "130", "140", "160"):
        for part in lines[code].parts:
            if part.total > 0:
                parts.append((part.label, part.total, part.source_url or part.url or pnl_url))
    parts.sort(key=lambda part: -part[1])
    spent = sum((amount for _label, amount, _url in parts), ZERO)
    top = parts[:8]
    rest = sum((amount for _label, amount, _url in parts[8:]), ZERO)
    if rest:
        top.append((_("Other lines"), rest, reverse("reporting:expenses") + tag))
    overview.expenses = [(label, amount, share(amount, spent), url) for label, amount, url in top]

    # What needs attention before the month can be closed
    attention = overview.attention
    if sheet.check == "bad":
        attention.append(("danger", _("The balance sheet doesn't balance: total assets and total liabilities differ."),
                          balance_url))  # fmt: skip
    if sheet.opening_differences:
        attention.append(("warning", _("The opening differs from the previous month as closed on %(count)s lines.")
                          % {"count": len(sheet.opening_differences)}, balance_url))  # fmt: skip
    if statement.unassigned:
        total = sum((amount for _row, amount in statement.unassigned), ZERO)
        attention.append(("warning", _("%(count)s «Дт-Кт» credits ($ %(total)s) go to no P&L line.")
                          % {"count": len(statement.unassigned), "total": f"{total:,.0f}".replace(",", " ")},
                          pnl_url))  # fmt: skip
    zone = stock_zone.build(month)
    estimated = [line for line in zone.goods.lines + zone.materials.lines
                 if line.estimated and (line.opening.usd or line.closing.usd)]  # fmt: skip
    if estimated:
        attention.append(("warning", _("%(count)s stock items are valued at a stand-in price (no price of their own).")
                          % {"count": len(estimated)}, reverse("reporting:stock_zone") + tag))  # fmt: skip
    if previous < today.replace(day=1) and balance_sheet._closed(previous) is None:
        attention.append(("info", _("%(month)s is over but not closed.") % {"month": previous.strftime("%m.%Y")},
                          reverse("reporting:balance_sheet") + f"?month={previous:%Y-%m}"))  # fmt: skip
    if month_end < today and not sheet.closed:
        attention.append(("info", _("This month is over: check it and close it on the balance sheet."), balance_url))
    return overview
