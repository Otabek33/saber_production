"""The month's excise on sales, as the workbook's «Зона сборки» (column BE) and «Дт-Кт» («Акциз», «Прочие») work it
out: each product's units sold × its litres × its group's rate per litre (UZS), in USD at the month's rate — the
rate «Продажа» counts the month at.

* **Units**: the month's sales of the product («Продажа»: SmartUp's shipments, returns less) — export aside, which
  bears no excise (the workbook takes the «Казак» lines off).
* **Rate**: the product's excise group's rate in force in the month (ExciseRate from that month or before). A
  product with no group (water) bears none; one whose group has no rate yet is listed to fix.

The «Дт-Кт» row marked the excise account (DtKtRow.collects_excise) is credited with the total in «Прочие» by itself
(settlements.dtkt), so the P&L's «Акциз» follows.
"""

import datetime
from dataclasses import dataclass, field
from decimal import Decimal

from finance_saber.core.memo import memoized

ZERO = Decimal(0)


@dataclass
class Line:
    product: object
    group: object  # ExciseGroup | None
    units: int = 0  # sold, returns less
    export_units: int = 0  # of them, export: no excise
    per_liter: Decimal | None = None  # UZS, the group's rate in the month (None: no rate yet)
    rate: Decimal | None = None  # the month's UZS per USD

    @property
    def taxed(self) -> int:
        return self.units - self.export_units

    @property
    def liters(self) -> Decimal:
        return self.taxed * self.product.volume

    @property
    def uzs(self) -> Decimal:
        return self.liters * self.per_liter if self.per_liter is not None else ZERO

    @property
    def per_unit(self) -> Decimal | None:
        """USD per unit, as «Зона сборки»'s column BE."""
        if self.per_liter is None or not self.rate:
            return None
        return self.per_liter * self.product.volume / self.rate

    @property
    def usd(self) -> Decimal:
        return self.uzs / self.rate if self.rate else ZERO


@dataclass
class Group:
    group: object
    per_liter: Decimal | None
    lines: list = field(default_factory=list)

    @property
    def liters(self) -> Decimal:
        return sum((line.liters for line in self.lines), ZERO)

    @property
    def uzs(self) -> Decimal:
        return sum((line.uzs for line in self.lines), ZERO)

    @property
    def usd(self) -> Decimal:
        return sum((line.usd for line in self.lines), ZERO)


@dataclass
class Month:
    month: datetime.date
    rate: Decimal | None
    groups: list = field(default_factory=list)  # [Group] with sales this month
    untaxed: list = field(default_factory=list)  # [Line] products sold with no excise group

    @property
    def lines(self) -> list:
        return [line for group in self.groups for line in group.lines]

    @property
    def unrated(self) -> list:
        """Products sold whose group has no rate for the month: their excise is missing."""
        return [line for line in self.lines if line.per_liter is None and line.taxed]

    @property
    def liters(self) -> Decimal:
        return sum((group.liters for group in self.groups), ZERO)

    @property
    def uzs(self) -> Decimal:
        return sum((group.uzs for group in self.groups), ZERO)

    @property
    def usd(self) -> Decimal:
        return sum((group.usd for group in self.groups), ZERO)


@memoized
def build(month: datetime.date) -> Month:
    from finance_saber.reporting import sales

    from .models import ExciseGroup

    month = month.replace(day=1)
    report = sales.build(month)
    groups = {group.pk: Group(group, getattr(group.rate_on(month), "per_liter", None))
              for group in ExciseGroup.objects.all()}  # fmt: skip
    found = Month(month, report.rate)
    for item in report.products:
        figures, product = item.figures, item.product
        if not figures.units:
            continue
        group = groups.get(product.excise_group_id)
        line = Line(product, group.group if group else None, figures.units, figures.export_units,
                    group.per_liter if group else None, report.rate)  # fmt: skip
        if group is None:
            found.untaxed.append(line)
        else:
            group.lines.append(line)
    found.groups = [group for group in groups.values() if group.lines]
    return found


def total(month: datetime.date) -> Decimal:
    """The month's excise on sales, USD."""
    return build(month).usd
