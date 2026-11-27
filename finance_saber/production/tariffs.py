"""Service tariffs: what a contractor charges per unit for bottling or marking (ServiceTariff), and what a batch it
bottled owes it.

A batch («Выпуск за день») names who bottled it (ProductionRun.contractor). Its service lines — the recipe's
bottling and marking, one per unit — then cost the contractor's tariff on the batch's day (the latest from on or
before it), without VAT: production cost and the stock report take that, and Settlements («Дт-Кт») credits the
contractor the amount without VAT as «Услуги» and the VAT as «Зачёт НДС». A service without a tariff for that
contractor keeps the older rule (its month's acts).
"""

import bisect
import datetime
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from .models import Material, ProductionRun, RunLine, ServiceTariff

ZERO = Decimal(0)


@dataclass
class Charge:
    """A tariff on a day: per unit, in its currency."""

    tariff: ServiceTariff

    @property
    def net(self) -> Decimal:
        return self.tariff.net_price

    @property
    def vat(self) -> Decimal:
        return self.tariff.price - self.tariff.net_price

    def usd(self, value: Decimal, rate: Decimal | None) -> Decimal | None:
        if self.tariff.currency == "USD":
            return value
        return value / rate if rate else None

    def uzs(self, value: Decimal, rate: Decimal | None) -> Decimal | None:
        if self.tariff.currency == "UZS":
            return value
        return value * rate if rate else None


class Tariffs:
    """Every tariff, to find the one a contractor's service had on a day."""

    def __init__(self):
        self.dates = defaultdict(list)  # (service, contractor): [valid from…]
        self.rows = defaultdict(list)
        for tariff in ServiceTariff.objects.order_by("valid_from", "pk"):
            key = (tariff.service_id, tariff.contractor_id)
            self.dates[key].append(tariff.valid_from)
            self.rows[key].append(tariff)

    def on(self, service_id: int, contractor_id: int | None, day: datetime.date) -> Charge | None:
        """The contractor's tariff for the service on ``day``: the latest from on or before it."""
        if contractor_id is None:
            return None
        key = (service_id, contractor_id)
        index = bisect.bisect_right(self.dates.get(key, []), day)
        return Charge(self.rows[key][index - 1]) if index else None

    def contractors(self) -> set:
        """The contractors with any tariff."""
        return {contractor for _service, contractor in self.rows}


def last_contractors() -> dict:
    """{product id: who bottled its latest batch}: the daily page's default."""
    found = {}
    for product_id, contractor_id in (
        ProductionRun.objects.filter(contractor__isnull=False).order_by("date", "pk")
        .values_list("product_id", "contractor_id")
    ):  # fmt: skip
        found[product_id] = contractor_id
    return found


@dataclass
class Bill:
    """What a contractor's batches owe it in a month, USD."""

    net: Decimal = ZERO
    vat: Decimal = ZERO


@dataclass
class RunBill:
    """What one batch owes the contractor that bottled it, USD."""

    run: ProductionRun
    net: Decimal = ZERO
    vat: Decimal = ZERO


def run_bills(start: datetime.date, end: datetime.date, rates) -> list[RunBill]:
    """The posted batches of these days that owe their contractor: each service line by its tariff, in date order."""
    tariffs = Tariffs()
    found = {}
    lines = RunLine.objects.filter(
        run__status=ProductionRun.Status.POSTED, run__contractor__isnull=False, run__date__range=(start, end),
        material__kind=Material.Kind.SERVICE,
    ).select_related("run__product", "run__contractor__parent").order_by("run__date", "run_id")  # fmt: skip
    for line in lines:
        charge = tariffs.on(line.material_id, line.run.contractor_id, line.run.date)
        used = line.consumed or ZERO
        if charge is None or not used:
            continue
        rate = rates.on(line.run.date)
        net, vat = charge.usd(charge.net * used, rate), charge.usd(charge.vat * used, rate)
        if net is None:
            continue
        bill = found.setdefault(line.run_id, RunBill(line.run))
        bill.net += net
        bill.vat += vat or ZERO
    return list(found.values())


def bills(start: datetime.date, end: datetime.date, rates) -> dict:
    """{contractor id: Bill} for the posted batches of these days."""
    found = defaultdict(Bill)
    for bill in run_bills(start, end, rates):
        found[bill.run.contractor_id].net += bill.net
        found[bill.run.contractor_id].vat += bill.vat
    return found


def product_services(product, run=None) -> list:
    """The services a batch of ``product`` takes, one line each (material, quantity_per_unit): a posted run's own,
    else the product's from the services handbook (its recipe's service lines)."""
    if run is not None and run.pk and run.is_posted:
        return [line for line in run.lines.select_related("material") if line.material.kind == Material.Kind.SERVICE]
    return list(product.recipe.filter(material__kind=Material.Kind.SERVICE).select_related("material"))


def prices_on(day: datetime.date, rate) -> dict:
    """{contractor id: {service id: per unit without VAT, UZS}} on ``day``: the production calculation shows them as
    the contractor is chosen."""
    tariffs = Tariffs()
    found = defaultdict(dict)
    for service_id, contractor_id in tariffs.rows:
        charge = tariffs.on(service_id, contractor_id, day)
        uzs = charge.uzs(charge.net, rate) if charge else None
        if uzs is not None:
            found[str(contractor_id)][str(service_id)] = float(round(uzs, 4))
    return dict(found)
