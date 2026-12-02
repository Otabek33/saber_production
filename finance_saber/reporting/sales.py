"""«Продажа»: the month's sales by organisation and product, what they cost and what is left — as the workbook's
«Продажа» sheet, from the shipments loaded from SmartUp's «Конструктор отчётов по продажам».

* **Organisation**: a customer's «Дт-Кт» key — its company code (every firm with the code counts as one
  distributor: OU7 and its shops), else its head company. Named as its «Дт-Кт» row.
* **Revenue**: each line's amount, UZS with VAT (SmartUp's; a distributor billed at transfer prices — OU7 — at
  quantity × its price: revenue.py), in USD at the month's last rate, as «Дт-Кт» counts the warehouse. VAT is
  taken out at 12 %; export bears none and counts in the dollars it was billed in. A return counts against the
  month.
* **Cost**: the units at the product's average price of the month in «Остатки в USD» (stock_zone), as the sheet
  takes «Зона сборки»'s — without VAT, so margin is revenue without VAT less cost.
* **Compensations**: the distributor's compensation of the month (settlements.Compensation: pay less its own share,
  OMD, promotions, defects), without VAT, in USD at the same rate — the sheet's «Скидка / Зарплата / Аренда».
  Profit = margin less compensations.
* **Checks**: units against the stock report's issue of the month, products without a cost, lines of a transfer-
  price distributor without a price, and the sales plan by product.
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from finance_saber.core.memo import memoized
from finance_saber.production.models import ProductShipmentLine
from finance_saber.production.revenue import TransferPrices, organisation

from .expenses import Rates, month_span

ZERO = Decimal(0)


@dataclass
class Figures:
    """Shipment lines added up: units, revenue with VAT (UZS), cost (USD)."""

    units: int = 0
    gross: Decimal = ZERO  # UZS (with VAT, unless export), returns less: to rank by
    usd: Decimal = ZERO  # USD with VAT, each line at the month's rate (an export line in dollars: as billed)
    vat_usd: Decimal = ZERO  # its VAT (none on export)
    export_usd: Decimal = ZERO  # of ``usd``, export
    export_units: int = 0  # of ``units``, export
    export_cost: Decimal = ZERO  # of ``cost``, export
    smartup: Decimal = ZERO  # SmartUp's own amounts, UZS (differs from gross at transfer prices)
    cost: Decimal = ZERO  # USD
    uncosted: int = 0  # units of products without a price this month
    unpriced: int = 0  # units of a transfer-price distributor's products without a price
    returned: int = 0  # units returned (counted in ``units`` already, negative)
    rate: Decimal | None = None

    def add(self, other: "Figures"):
        for name in (
            "units",
            "gross",
            "usd",
            "vat_usd",
            "export_usd",
            "export_units",
            "export_cost",
            "smartup",
            "cost",
            "uncosted",
            "unpriced",
            "returned",
        ):
            setattr(self, name, getattr(self, name) + getattr(other, name))

    @property
    def revenue_vat(self):  # USD with VAT
        return self.usd if self.rate or not self.gross else None

    @property
    def vat(self):
        return None if self.revenue_vat is None else self.vat_usd

    @property
    def revenue(self):  # USD without VAT
        usd = self.revenue_vat
        return None if usd is None else usd - self.vat

    @property
    def margin(self):
        return None if self.revenue is None else self.revenue - self.cost

    @property
    def percent(self):
        if not self.revenue or self.margin is None:
            return None
        return self.margin / self.revenue * 100

    @property
    def price(self):  # USD per unit, with VAT
        return self.revenue_vat / self.units if self.units and self.revenue_vat is not None else None

    @property
    def unit_cost(self):
        return self.cost / self.units if self.units else None


@dataclass
class Item:
    """A product within an organisation (or overall)."""

    product: object
    figures: Figures
    plan: int | None = None

    @property
    def plan_percent(self):
        return self.figures.units / self.plan * 100 if self.plan else None


@dataclass
class Organisation:
    key: object
    label: str  # the firm's name, as its «Дт-Кт» row has it
    figures: Figures
    short: str = ""  # the workbook's short name («Коканд», «Хавас»)
    row: object = None  # its «Дт-Кт» row
    items: list = field(default_factory=list)
    channels: set = field(default_factory=set)
    transfer: bool = False  # billed at transfer prices
    compensation: Decimal = ZERO  # USD without VAT
    compensated: bool = False  # has a compensation this month

    @property
    def profit(self):
        margin = self.figures.margin
        return None if margin is None else margin - self.compensation


@dataclass
class Report:
    month: datetime.date
    rate: Decimal | None
    organisations: list
    products: list
    channels: list  # (channel, Figures)
    total: Figures
    compensation: Decimal = ZERO
    stock_issue: Decimal | None = None  # the stock report's finished goods issue, units
    lines: int = 0

    @property
    def profit(self):
        margin = self.total.margin
        return None if margin is None else margin - self.compensation

    @property
    def stock_difference(self):
        return None if self.stock_issue is None else Decimal(self.total.units) - self.stock_issue

    @property
    def uncosted(self):
        return [item for item in self.products if item.figures.uncosted]

    @property
    def unpriced(self):
        return [org for org in self.organisations if org.figures.unpriced]


def labels() -> dict:
    """{organisation key: its «Дт-Кт» row}: the row of its company code, or of its firm — named as «Дт-Кт» names it
    (the firm's own name; the workbook's short name beside it)."""
    from finance_saber.settlements.dtkt import row_key
    from finance_saber.settlements.models import DtKtRow

    found = {}
    for row in DtKtRow.objects.select_related("company__parent").order_by("-is_active", "position"):
        key = row_key(row)
        if key is not None:
            found.setdefault(key, row)
    return found


def _organisation(key, row, head, rate) -> Organisation:
    """An organisation named as its «Дт-Кт» row (else its head company), its short name beside."""
    if row is None:
        return Organisation(key, head.name, figures=Figures(rate=rate))
    short = row.short_name if row.short_name and row.short_name != row.name else ""
    return Organisation(key, row.name, short=short, row=row, figures=Figures(rate=rate))


@memoized
def build(month: datetime.date, stock=None, until: datetime.date | None = None) -> Report:
    """The month's sales; with ``until``, only up to that day (in USD at its rate) — the home page's month so far."""
    from finance_saber.sales.models import Plan
    from finance_saber.settlements.models import Compensation

    from . import stock_zone

    start, end = month_span(month)
    if until is not None and start <= until < end:
        end = until
    rate = Rates().on(end)
    stock = stock or stock_zone.build(start, targets=(stock_zone.PRODUCTS,))
    prices = {line.item.pk: line.price for line in stock.goods.lines if line.price}
    stock_issue = sum((line.outgo.quantity for line in stock.goods.lines), ZERO)
    transfer = TransferPrices()
    names = labels()
    lines = (
        ProductShipmentLine.objects.filter(
            shipment__date__range=(start, end), shipment__is_cancelled=False
        ).select_related("product", "shipment__customer__parent")
    )  # fmt: skip
    cells = defaultdict(lambda: Figures(rate=rate))  # (organisation, product): figures
    orgs = {}
    channels = defaultdict(lambda: Figures(rate=rate))
    count = 0
    for line in lines:
        count += 1
        shipment = line.shipment
        whose = organisation(shipment.customer)
        amount = transfer.amount(line, shipment, whose)
        sign = -1 if shipment.is_return else 1
        usd = amount.in_usd(rate) or ZERO
        figures = Figures(rate=rate, units=sign * line.quantity, gross=sign * amount.value, smartup=sign * line.amount,
                          usd=sign * usd, vat_usd=sign * usd * amount.vat_share,
                          export_usd=sign * usd if amount.export else ZERO)  # fmt: skip
        if amount.export:
            figures.export_units = figures.units
        price = prices.get(line.product_id)
        if price is None:
            figures.uncosted = line.quantity
        else:
            figures.cost = figures.units * price
            if amount.export:
                figures.export_cost = figures.cost
        if amount.missing:
            figures.unpriced = line.quantity
        if shipment.is_return:
            figures.returned = line.quantity
        cells[(whose, line.product)].add(figures)
        channels[shipment.channel or "—"].add(figures)
        if whose not in orgs:
            head = shipment.customer.head
            orgs[whose] = _organisation(whose, names.get(whose), head, rate)
        orgs[whose].channels.add(shipment.channel or "—")
        orgs[whose].transfer = orgs[whose].transfer or amount.transfer or amount.missing
    plans = dict(
        Plan.objects.filter(kind=Plan.Kind.SALES, year=start.year, month=start.month).values_list(
            "product_id", "quantity"
        )
    )
    by_product = defaultdict(lambda: Figures(rate=rate))
    for (whose, product), figures in cells.items():
        orgs[whose].items.append(Item(product, figures))
        orgs[whose].figures.add(figures)
        by_product[product].add(figures)
    total = Figures(rate=rate)
    for org in orgs.values():
        org.items.sort(key=lambda item: -(item.figures.gross))
        total.add(org.figures)
    compensation = ZERO
    for item in Compensation.objects.filter(month=start).select_related("company__parent").prefetch_related("agents"):
        usd = item.total / rate if rate else ZERO
        compensation += usd
        whose = organisation(item.company) if item.company_id else None
        if whose is None:
            continue
        if whose not in orgs:
            orgs[whose] = _organisation(whose, names.get(whose), item.company.head, rate)
        orgs[whose].compensation += usd
        orgs[whose].compensated = True
    products = [Item(product, figures, plans.get(product.pk)) for product, figures in by_product.items()]
    products.sort(key=lambda item: -item.figures.gross)
    return Report(
        month=start, rate=rate,
        organisations=sorted(orgs.values(), key=lambda org: -(org.figures.gross)),
        products=products,
        channels=sorted(channels.items(), key=lambda pair: -pair[1].gross),
        total=total, compensation=compensation, stock_issue=stock_issue, lines=count,
    )  # fmt: skip
