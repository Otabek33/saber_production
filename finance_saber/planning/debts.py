"""What each region's firms owe, for collecting it: per firm its debt (Settlements, UZS), last payment and last
shipment; regions winding down (Region.closing_from) and what was shipped there after they started closing; debtors
in no region at all.

A firm (a head company with its filials, as Settlements counts it) is in the region its company is in, else the one
its filials or its bank counterparties are in.
"""

import datetime
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from django.db.models import Max

ZERO = Decimal(0)


@dataclass
class Firm:
    company: object
    debt: Decimal
    region_id: int | None
    last_payment: datetime.date | None = None
    last_shipment: datetime.date | None = None


@dataclass
class RegionDebt:
    region: object
    firms: list = field(default_factory=list)  # [Firm], the largest debt first

    @property
    def debt(self) -> Decimal:
        return sum((firm.debt for firm in self.firms), ZERO)

    @property
    def last_payment(self) -> datetime.date | None:
        return max((firm.last_payment for firm in self.firms if firm.last_payment), default=None)


def company_regions() -> dict:
    """{head company id: region id}: its own region, else its filials', else its bank counterparties' (the most)."""
    from finance_saber.cashbook.models import Company, Counterparty
    from finance_saber.settlements.ledger import head_ids

    heads = head_ids()
    own, votes = {}, defaultdict(Counter)
    for company_id, region_id in Company.objects.exclude(region=None).values_list("pk", "region_id"):
        head = heads.get(company_id, company_id)
        if head == company_id:
            own[head] = region_id
        else:
            votes[head][region_id] += 2  # a filial's region weighs more than a bank line's
    for company_id, region_id in Counterparty.objects.exclude(region=None).exclude(company=None).values_list(
            "company_id", "region_id"):  # fmt: skip
        votes[heads.get(company_id, company_id)][region_id] += 1
    found = {head: counter.most_common(1)[0][0] for head, counter in votes.items()}
    found.update(own)
    return found


def _last_dates() -> tuple[dict, dict]:
    """({head id: last payment day}, {head id: last shipment day})."""
    from finance_saber.cashbook.models import Kind, Operation
    from finance_saber.production.models import ProductShipment
    from finance_saber.settlements.ledger import head_ids

    heads = head_ids()
    payments, shipments = {}, {}
    for company_id, last in (Operation.objects.posted().filter(kind=Kind.INCOME, counterparty__company__isnull=False)
                             .values_list("counterparty__company_id").annotate(last=Max("date"))):  # fmt: skip
        head = heads.get(company_id, company_id)
        payments[head] = max(last, payments.get(head, last))
    for company_id, last in (ProductShipment.objects.filter(is_cancelled=False, is_return=False)
                             .values_list("customer_id").annotate(last=Max("date"))):  # fmt: skip
        head = heads.get(company_id, company_id)
        shipments[head] = max(last, shipments.get(head, last))
    return payments, shipments


def firms(on_date: datetime.date) -> list[Firm]:
    """Every firm that owes us at ``on_date``'s end (Settlements), the largest debt first."""
    from finance_saber.settlements import ledger

    regions = company_regions()
    payments, shipments = _last_dates()
    found = []
    for row in ledger.balances(on_date):
        if row.balance <= 0:
            continue
        pk = row.partner.pk
        found.append(Firm(row.partner, row.balance, regions.get(pk), payments.get(pk), shipments.get(pk)))
    return sorted(found, key=lambda firm: -firm.debt)


def by_region(on_date: datetime.date) -> tuple[dict, list]:
    """({region id: RegionDebt}, [Firm in no region])."""
    from finance_saber.cashbook.models import Region

    regions = Region.objects.in_bulk()
    found, nowhere = {}, []
    for firm in firms(on_date):
        if firm.region_id in regions:
            found.setdefault(firm.region_id, RegionDebt(regions[firm.region_id])).firms.append(firm)
        else:
            nowhere.append(firm)
    return found, nowhere


def shipped_while_closing(region=None, since: datetime.date | None = None) -> list:
    """[(shipment, region)]: shipments to firms of a region after it started closing — nothing should go there."""
    from finance_saber.cashbook.models import Region
    from finance_saber.production.models import ProductShipment
    from finance_saber.settlements.ledger import head_ids

    closing = Region.objects.exclude(closing_from=None)
    if region is not None:
        closing = closing.filter(pk=region.pk)
    closing = {item.pk: item for item in closing}
    if not closing:
        return []
    regions, heads = company_regions(), head_ids()
    earliest = min(item.closing_from for item in closing.values())
    first = max(earliest, since or earliest)
    shipments = (ProductShipment.objects.filter(is_cancelled=False, is_return=False, date__gte=first)
                 .select_related("customer").order_by("-date"))  # fmt: skip
    found = []
    for shipment in shipments:
        region_id = regions.get(heads.get(shipment.customer_id, shipment.customer_id))
        item = closing.get(region_id)
        if item is not None and shipment.date >= item.closing_from:
            found.append((shipment, item))
    return found
