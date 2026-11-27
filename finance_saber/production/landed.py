"""Landed cost of imported materials (себестоимость импорта): the invoice plus its part of the costs of bringing
the goods in — commission, freight, customs fee and duty, the declarant, local transport — as the «Импорт» sheet of
the «БАЛАНС» workbook works it out, per unit.

A LandedCost belongs to one or more receipts. It is shared out among their lines:

* by value — each line's part of the receipts' amount (as on the invoice), or
* by quantity — each line's part of the units received;

to the tiyin, the last line taking what rounding leaves, so the parts add up to the cost. The VAT paid at customs
is not shared: it isn't a cost, it is offset.

Some costs aren't typed at all (LandedRule): each month, the money paid on a «Оборот» line — import transport from
the cash desk, certificates from the bank — is that cost, shared out among the month's import receipts (in a
foreign currency), as the sheet takes «Транс имп» and «Дек/сер/и дурги услуги» from «ДтКт-Сырье».

Costing (costing.py) prices a delivery at (its amount + its landed costs) / quantity, so a can or a lid costs what
it took to get it to the warehouse. Nothing here is stored: it is worked out from the documents whenever asked.
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Prefetch

from finance_saber.reporting.expenses import Rates

from .models import LandedCost, LandedRule, MaterialReceipt, MaterialReceiptLine

ZERO = Decimal(0)
CENT = Decimal("0.01")
COST_KINDS = [kind for kind in LandedCost.Kind if kind != LandedCost.Kind.IMPORT_VAT]


def cost_in(cost: LandedCost, rates: Rates) -> tuple[Decimal, Decimal | None]:
    """The cost in UZS and in USD, at its own rate (else the rate of its date)."""
    rate = cost.rate or rates.on(cost.date)
    if cost.currency == "USD":
        return ((cost.amount * rate).quantize(CENT, rounding=ROUND_HALF_UP) if rate else ZERO), cost.amount
    return cost.amount, (cost.amount / rate if rate else None)  # unrounded: several ГТД add up as on the sheet


def shares(cost: LandedCost, lines: list) -> dict[int, Decimal]:
    """{line pk: its fraction of the cost}, by the cost's basis; by quantity when the lines have no value."""
    weight = {}
    if cost.basis == LandedCost.Basis.VALUE:
        weight = {line.pk: line.amount for line in lines}
    if not sum(weight.values(), ZERO):
        weight = {line.pk: line.quantity for line in lines}
    total = sum(weight.values(), ZERO)
    return {pk: value / total for pk, value in weight.items()} if total else {}


def split(amount: Decimal, fractions: dict[int, Decimal]) -> dict[int, Decimal]:
    """``amount`` in tiyins by the fractions; the last part takes what rounding leaves."""
    parts, left = {}, amount
    items = list(fractions.items())
    for index, (pk, fraction) in enumerate(items):
        part = left if index == len(items) - 1 else (amount * fraction).quantize(CENT, rounding=ROUND_HALF_UP)
        parts[pk] = part
        left -= part
    return parts


@dataclass
class Allocation:
    """What the landed costs add to receipt lines."""

    uzs: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(lambda: ZERO)))  # line: kind: UZS
    usd: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(lambda: ZERO)))  # line: kind: USD
    vat_uzs: dict = field(default_factory=lambda: defaultdict(lambda: ZERO))  # line: import VAT, UZS

    def extra(self, line_pk: int) -> Decimal:
        """All the costs on a line, UZS (the import VAT not among them)."""
        return sum(self.uzs[line_pk].values(), ZERO) if line_pk in self.uzs else ZERO

    def extra_usd(self, line_pk: int) -> Decimal:
        return sum(self.usd[line_pk].values(), ZERO) if line_pk in self.usd else ZERO


@dataclass
class RuleCost:
    """A month's cost counted from the money on a «Оборот» line (LandedRule): not stored, worked out."""

    rule: LandedRule
    month: datetime.date
    amount: Decimal  # USD
    receipts: list
    currency: str = "USD"
    rate = None
    pk = None
    company = None
    gtd_number = ""
    is_cost = True

    @property
    def kind(self) -> str:
        return self.rule.kind

    @property
    def basis(self) -> str:
        return self.rule.basis

    @property
    def date(self) -> datetime.date:
        from finance_saber.reporting.expenses import month_span

        return month_span(self.month)[1]

    def get_kind_display(self) -> str:
        return self.rule.get_kind_display()

    def get_basis_display(self) -> str:
        return self.rule.get_basis_display()

    @property
    def url(self) -> str:
        from django.urls import reverse

        return f"{reverse('reporting:turnover_detail')}?month={self.month:%Y-%m}&row=line%3A{self.rule.line_id}"


def import_receipts(month: datetime.date):
    """The month's import receipts: posted, in a foreign currency."""
    from finance_saber.reporting.expenses import month_span

    return MaterialReceipt.objects.posted().filter(date__range=month_span(month.replace(day=1))).exclude(currency="UZS")


def rule_costs(months) -> list[RuleCost]:
    """The rules' costs of these months: what was paid on each rule's line, over the month's import receipts."""
    from finance_saber.reporting import turnover

    rules = list(LandedRule.objects.filter(is_active=True).select_related("line"))
    found = []
    for month in sorted({month.replace(day=1) for month in months}):
        receipts = list(import_receipts(month).prefetch_related(
            Prefetch("lines", queryset=MaterialReceiptLine.objects.order_by("pk"))))  # fmt: skip
        if not rules or not receipts:
            continue
        money = turnover.line_totals(month, {rule.line_id for rule in rules})  # those lines alone: fast
        for rule in rules:
            amount = money.get(rule.line_id, ZERO).quantize(CENT, rounding=ROUND_HALF_UP)
            if amount > 0:  # paid out, less what came back
                found.append(RuleCost(rule, month, amount, receipts))
    return found


def import_months():
    """The months that have import receipts."""
    return {day.replace(day=1) for day in MaterialReceipt.objects.posted().exclude(currency="UZS")
            .values_list("date", flat=True)}  # fmt: skip


def _share(found: "Allocation", cost, receipts, rates: Rates):
    receipt_lines = [line for receipt in receipts for line in receipt.lines.all() if line.quantity]
    fractions = shares(cost, receipt_lines)
    if not fractions:
        return
    uzs, usd = cost_in(cost, rates)
    for pk, part in split(uzs, fractions).items():
        if cost.is_cost:
            found.uzs[pk][cost.kind] += part
        else:
            found.vat_uzs[pk] += part
    if usd is not None and cost.is_cost:
        for pk, part in split(usd, fractions).items():
            found.usd[pk][cost.kind] += part


def allocate(costs=None, rates: Rates | None = None, months=None) -> Allocation:
    """Share every landed cost (or those given) out among its receipts' lines; with the rules' costs of every month
    with imports (or of the months given)."""
    rates = rates or Rates()
    lines = Prefetch("lines", queryset=MaterialReceiptLine.objects.order_by("pk"))
    everything = costs is None
    costs = (LandedCost.objects.all() if everything else costs).prefetch_related(
        Prefetch("receipts", queryset=MaterialReceipt.objects.posted().prefetch_related(lines))
    )
    found = Allocation()
    for cost in costs:
        _share(found, cost, cost.receipts.all(), rates)
    if everything and months is None:
        months = import_months()
    for cost in rule_costs(months or []):
        _share(found, cost, cost.receipts, rates)
    return found


def line_usd(line: MaterialReceiptLine, rates: Rates) -> Decimal | None:
    """A receipt line's invoice amount in USD: as invoiced, else at the receipt's rate (or that of its date)."""
    receipt = line.receipt
    if receipt.currency == "USD":
        return line.currency_amount
    rate = receipt.usd_rate or rates.on(receipt.date)
    return line.amount / rate if rate else None


@dataclass
class Row:
    """A delivered material with its landed cost."""

    line: MaterialReceiptLine
    invoice_usd: Decimal | None
    costs_usd: dict  # kind: USD
    extra_uzs: Decimal

    @property
    def total_usd(self) -> Decimal | None:
        return None if self.invoice_usd is None else self.invoice_usd + sum(self.costs_usd.values(), ZERO)

    @property
    def unit_usd(self) -> Decimal | None:
        total = self.total_usd
        return total / self.line.quantity if total is not None and self.line.quantity else None

    @property
    def invoice_price_usd(self) -> Decimal | None:
        return self.invoice_usd / self.line.quantity if self.invoice_usd is not None and self.line.quantity else None

    @property
    def total_uzs(self) -> Decimal:
        return self.line.amount + self.extra_uzs

    @property
    def unit_uzs(self) -> Decimal | None:
        return self.total_uzs / self.line.quantity if self.line.quantity else None


@dataclass
class Report:
    month: datetime.date
    rows: list
    kinds: list  # the cost kinds with anything this month, in the order of LandedCost.Kind
    costs: list  # the landed costs of these receipts

    def total(self, kind: str) -> Decimal:
        return sum((row.costs_usd.get(kind, ZERO) for row in self.rows), ZERO)

    @property
    def invoice_usd(self) -> Decimal:
        return sum((row.invoice_usd or ZERO for row in self.rows), ZERO)

    @property
    def total_usd(self) -> Decimal:
        return sum((row.total_usd or ZERO for row in self.rows), ZERO)

    @property
    def extra_usd(self) -> Decimal:
        return self.total_usd - self.invoice_usd

    @property
    def import_vat_uzs(self) -> Decimal:
        rates = Rates()
        return sum((cost_in(cost, rates)[0] for cost in self.costs if not cost.is_cost), ZERO)


def report(month: datetime.date, supplier: int | None = None, gtd: str = "") -> Report:
    """The month's imported deliveries — receipts in a foreign currency, or with landed costs — line by line."""
    from finance_saber.reporting.expenses import month_span

    start, end = month_span(month.replace(day=1))
    receipts = MaterialReceipt.objects.posted().filter(date__range=(start, end))
    receipts = receipts.exclude(currency="UZS") | receipts.filter(landed_costs__isnull=False)
    if supplier:
        receipts = receipts.filter(supplier_id=supplier)
    if gtd:
        receipts = receipts.filter(landed_costs__gtd_number__icontains=gtd)
    receipts = receipts.distinct()
    costs = LandedCost.objects.filter(receipts__in=receipts).distinct()
    rates = Rates()
    allocation = allocate(costs, rates, months=[month])
    lines = (
        MaterialReceiptLine.objects.filter(receipt__in=receipts)
        .select_related("receipt__supplier", "material")
        .order_by("receipt__date", "receipt_id", "pk")
    )
    rows = [Row(line, line_usd(line, rates), dict(allocation.usd.get(line.pk, {})), allocation.extra(line.pk))
            for line in lines]  # fmt: skip
    used = {kind for row in rows for kind, value in row.costs_usd.items() if value}
    return Report(month.replace(day=1), rows, [kind for kind in COST_KINDS if kind in used],
                  [*rule_costs([month]), *costs])  # fmt: skip
