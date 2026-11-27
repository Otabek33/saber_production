"""What a shipment line brings the factory, UZS with VAT: one rule for «Продажа», margin and «Дт-Кт».

SmartUp's amount — what the customer was invoiced, as the workbook's «Продажа» (H = SmartUp's sum ÷ the rate), its
P&L and its «Дт-Кт» take it. A transfer price (TransferPrice) is an override, for a product an organisation is billed
at a set price that SmartUp doesn't show; without one the line keeps SmartUp's amount.

An export shipment (ProductShipment.is_export) bears no VAT (0 %), and is billed in dollars: a line with its USD
amount (price list price × quantity) counts that, not SmartUp's UZS at SmartUp's rate.
"""

import bisect
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from .models import VAT_RATE, TransferPrice

VAT = Decimal(VAT_RATE)


def organisation(company):
    """Whose sales a customer's are: its company code, else its head company (as «Дт-Кт» rows)."""
    from finance_saber.settlements.dtkt import _key

    return _key(company)


@dataclass
class Amount:
    value: Decimal  # UZS (with VAT, unless export)
    transfer: bool = False  # at a transfer price
    missing: bool = False  # the organisation bills at transfer prices, this product has none: SmartUp's amount
    export: bool = False  # no VAT
    usd: Decimal | None = None  # billed in dollars: this, not ``value`` at a rate

    def in_usd(self, rate) -> Decimal | None:
        if self.usd is not None:
            return self.usd
        return self.value / rate if rate else None

    @property
    def vat_share(self) -> Decimal:
        """The part of the amount that is VAT: 12/112, nothing for export."""
        return Decimal(0) if self.export else VAT / (100 + VAT)


class TransferPrices:
    """Every transfer price, by organisation and product."""

    def __init__(self):
        self.dates = defaultdict(list)
        self.prices = defaultdict(list)
        self.organisations = set()
        for item in TransferPrice.objects.select_related("company__parent").order_by("valid_from", "pk"):
            key = (organisation(item.company), item.product_id)
            self.dates[key].append(item.valid_from)
            self.prices[key].append(item.price)
            self.organisations.add(key[0])

    def on(self, whose, product_id, day) -> Decimal | None:
        key = (whose, product_id)
        index = bisect.bisect_right(self.dates.get(key, []), day)
        return self.prices[key][index - 1] if index else None

    def amount(self, line, shipment, whose=None) -> Amount:
        """The line's amount, UZS with VAT, unsigned (a return is negative where it is added up)."""
        whose = organisation(shipment.customer) if whose is None else whose
        if shipment.is_export:
            return Amount(line.amount, export=True, usd=line.usd_amount)
        if whose not in self.organisations:
            return Amount(line.amount)
        price = self.on(whose, line.product_id, shipment.date)
        if price is None:
            return Amount(line.amount)  # SmartUp's amount: what the customer was invoiced
        return Amount(price * line.quantity, transfer=True)
