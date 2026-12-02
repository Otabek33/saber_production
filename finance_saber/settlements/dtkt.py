"""«Дт-Кт»: each firm's debit and credit for a month, in USD, as the workbook's «ДтКт-Сырье» and
«Дт-Кт Внутр.Гр.» sheets.

A row (DtKtRow) is a firm or an item (НДС, зарплата, ОС…). For a month it has:

* the opening: its own opening balance in its first month, then the previous month's closing;
* money, from the cash desks and the bank by itself: the «Оборот» row of its company code or report
  line (reporting/turnover.py), each operation on the side it moved: money paid out to it is debit,
  money received from it credit. «Наличные» are the desks' cash, «Перечисление» the bank and cards,
  as in the workbook;
* the warehouse: our shipments to it are debit, its returns and the materials it supplied us credit.
  Taken from Production › Shipments (at the month's last rate) and Material receipts, unless the month
  has a warehouse entry for the row (typed in, or loaded with the workbook), which replaces them. A
  receipt is in UZS with VAT, as the supplier invoiced it: in USD at its own rate (the day's rate, else
  the Central Bank's of its date), the amount without VAT is the warehouse and its VAT the VAT offset,
  as the workbook's «Местный» journal counts them;
* services, VAT offset and other items: the month's entries (DtKtEntry). An import's landed costs
  (Production › Landed cost of imports) credit the firm they are owed to — the carrier, the broker — as
  services (VAT as VAT offset); the ГТД owed to no firm in particular credit the customs account
  («УГТК+СТК», DtKtRow.collects_customs): fee, duty and excise as warehouse, the import VAT as VAT offset,
  which the «НДС» row then offsets. An entry of that kind for the row in the month replaces them;
* the VAT offset account («НДС», DtKtRow.collects_vat) is the other side of every firm's VAT: its VAT
  debit is the month's VAT offset (credit) of all the other rows, the material receipts' VAT included,
  and its credit their VAT debits. Only VAT no firm row carries (expenses, sales) is an entry of its own;
* the excise account («Акциз», DtKtRow.collects_excise) is credited in «Прочие» with the month's excise on sales
  (production/excise.py: units sold × litres × the group's rate per litre), replacing the workbook's figure but
  not a typed one;
* the exchange difference, which the closing subtracts (as column «I» of the sheet).

Closing = opening + debit − credit − exchange difference. Positive: debit (the firm owes us; for a
supplier, our prepayment); negative: credit (we owe it).
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, Q, Sum, Value

from finance_saber.cashbook.models import Company
from finance_saber.core.memo import memoized
from finance_saber.production.models import MaterialReceipt, ProductShipment
from finance_saber.reporting import turnover
from finance_saber.reporting.expenses import Rates, month_span

from .models import SUPPLIER_SECTIONS, DtKtEntry, DtKtRow, EntryKind, Section

ZERO = Decimal(0)
CENT = Decimal("0.01")
HALF_CENT = Decimal("0.005")
MONEY_KINDS = ("cash", "bank")
KINDS = (*MONEY_KINDS, EntryKind.WAREHOUSE, EntryKind.SERVICES, EntryKind.VAT, EntryKind.OTHER)


def first_of(month: datetime.date) -> datetime.date:
    return month.replace(day=1)


def next_month(month: datetime.date) -> datetime.date:
    return (month.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)


@dataclass
class Line:
    """A row in a month."""

    row: DtKtRow
    opening: Decimal = ZERO
    debit: dict = field(default_factory=lambda: defaultdict(lambda: ZERO))  # {kind: USD}
    credit: dict = field(default_factory=lambda: defaultdict(lambda: ZERO))
    fx: Decimal = ZERO  # subtracted from the closing
    warehouse_from_system: bool = False  # shipments and receipts, no warehouse entry this month
    landed: dict = field(default_factory=dict)  # kind: USD, the landed costs counted (no entry of that kind)
    bottling: dict = field(default_factory=dict)  # kind: USD, the batches it bottled by tariff (no entry of that kind)
    receipts_vat: Decimal = ZERO  # of its VAT credit, the material receipts' (no warehouse entry this month)
    workbook_warehouse: Decimal | None = None  # the workbook's warehouse (debit less credit), beside the documents
    assets_received: Decimal = ZERO  # fixed assets paid to it that came in this month (the «ОС» register)
    excise: Decimal | None = None  # the excise account: the month's excise on sales, its «Прочие» credit (excise.py)
    workbook_excise: Decimal | None = None  # and the workbook's figure it replaced, as a check
    workbook_services_moved: Decimal = ZERO  # of its «Услуги» credit, the system's receipts (counted as warehouse)
    vat_from_rows: tuple = (ZERO, ZERO)  # the VAT offset account: the other rows' VAT, (debit, credit) here
    counted: bool = True  # False before the row's first month

    @property
    def turnover_debit(self) -> Decimal:
        return sum((self.debit[kind] for kind in KINDS), ZERO)

    @property
    def turnover_credit(self) -> Decimal:
        return sum((self.credit[kind] for kind in KINDS), ZERO)

    @property
    def closing(self) -> Decimal:
        return self.opening + self.turnover_debit - self.turnover_credit - self.fx

    @property
    def month_debit(self) -> Decimal:
        """The month's debit with a negative exchange difference in it: opening + debit − credit = closing."""
        return self.turnover_debit + (-self.fx if self.fx < 0 else ZERO)

    @property
    def month_credit(self) -> Decimal:
        """The month's credit with a positive exchange difference in it."""
        return self.turnover_credit + (self.fx if self.fx > 0 else ZERO)

    # A balance under half a cent (what's left of a sheet's rounding) is no balance.
    @property
    def opening_debit(self) -> Decimal:
        return self.opening if self.opening >= HALF_CENT else ZERO

    @property
    def opening_credit(self) -> Decimal:
        return -self.opening if self.opening <= -HALF_CENT else ZERO

    @property
    def closing_debit(self) -> Decimal:
        return self.closing if self.closing >= HALF_CENT else ZERO

    @property
    def closing_credit(self) -> Decimal:
        return -self.closing if self.closing <= -HALF_CENT else ZERO

    @property
    def empty(self) -> bool:
        """Nothing at all: no balance and no movement this month."""
        return not (self.opening.quantize(CENT) or self.closing.quantize(CENT) or self.turnover_debit
                    or self.turnover_credit or self.fx)  # fmt: skip

    @property
    def moved(self) -> bool:
        return bool(self.turnover_debit or self.turnover_credit or self.fx)

    def cell(self, side: str, kind: str) -> Decimal:
        return (self.debit if side == "debit" else self.credit)[kind]


TOTALS = {"opening", "opening_debit", "opening_credit", "turnover_debit", "turnover_credit", "fx", "month_debit",
          "month_credit", "closing", "closing_debit", "closing_credit"}  # fmt: skip


@dataclass
class Part:
    """A section of the report with its lines and their totals."""

    section: str
    label: str
    lines: list

    @property
    def is_supplier(self) -> bool:
        return self.section in SUPPLIER_SECTIONS

    def total(self, name: str) -> Decimal:
        return sum((getattr(line, name) for line in self.lines), ZERO)

    def cell(self, side: str, kind: str) -> Decimal:
        return sum((line.cell(side, kind) for line in self.lines), ZERO)

    @property
    def filled(self) -> int:
        return sum(1 for line in self.lines if line.moved)

    def __getattr__(self, name):  # part.opening_debit, part.closing… in templates
        if name in TOTALS:
            return self.total(name)
        raise AttributeError(name)


@dataclass
class Report:
    month: datetime.date
    parts: list
    no_rate: int = 0

    @property
    def lines(self) -> list:
        return [line for part in self.parts for line in part.lines]

    def total(self, name: str) -> Decimal:
        return sum((getattr(line, name) for line in self.lines), ZERO)

    def cell(self, side: str, kind: str) -> Decimal:
        return sum((line.cell(side, kind) for line in self.lines), ZERO)

    @property
    def moved(self) -> int:
        """How many firms have movement this month."""
        return sum(1 for line in self.lines if line.moved)

    @property
    def moved_label(self) -> str:
        return f"{self.moved} / {len(self.lines)}"

    @property
    def receivable(self) -> Decimal:
        """What the firms owe us at the month's end (debit balances)."""
        return self.total("closing_debit")

    @property
    def payable(self) -> Decimal:
        """What we owe them (credit balances)."""
        return self.total("closing_credit")

    @property
    def net(self) -> Decimal:
        return self.receivable - self.payable

    @property
    def opening(self) -> Decimal:
        return self.total("opening")


# --- What the month brings ---------------------------------------------------------------------------


def money(report: turnover.Turnover, until: datetime.date | None = None) -> dict:
    """{«Оборот» row slug: {"cash"|"bank": [debit, credit]}}: each operation on the side it moved (up to ``until``)."""
    cash_keys = {column.key for column in report.columns if set(column.accounts) <= set(turnover.CASH)}
    found = {}
    for _label, rows in report.groups:
        for row in rows:
            sides = {"cash": [ZERO, ZERO], "bank": [ZERO, ZERO]}
            for entry in row.entries:
                if until is not None and entry.operation.date > until:
                    continue
                for key, value in entry.cells.items():
                    kind = "cash" if key in cash_keys else "bank"
                    if value > 0:
                        sides[kind][0] += value  # paid out to it: debit
                    else:
                        sides[kind][1] -= value  # received from it: credit
            found[row.slug] = sides
    return found


def _code(company: Company):
    return company.fin_code if company.fin_code is not None else company.head.fin_code


def _key(company: Company):
    """Whose documents these are: the company's code, else (a firm without one) the head company itself."""
    code = _code(company)
    return code if code is not None else ("company", company.head.pk)


def row_key(row: DtKtRow):
    """The documents a row takes as its warehouse: its company code's, else its firm's (``row.company``)."""
    if row.company_code is not None:
        return row.company_code
    return _key(row.company) if row.company_id else None


def _transfer_prices():
    from finance_saber.production.revenue import TransferPrices

    return TransferPrices()


def _shipment_amount(shipment, code, transfer) -> Decimal | None:
    """A shipment's amount, UZS with VAT: SmartUp's, or — a distributor billed at transfer prices (OU7) — its lines
    at their prices (production/revenue.py)."""
    if code not in transfer.organisations:
        return shipment.amount_sum
    return sum((transfer.amount(line, shipment, code).value for line in shipment.lines.all()), ZERO)


def _shipment_usd(shipment, code, transfer, rate) -> Decimal | None:
    """A shipment's amount in USD: an export one billed in dollars as billed (its lines' USD amounts), else its UZS
    amount at ``rate``."""
    if shipment.is_export:
        lines = list(shipment.lines.all())
        if lines and all(line.usd_amount is not None for line in lines):
            return sum((line.usd_amount for line in lines), ZERO)
    uzs = _shipment_amount(shipment, code, transfer)
    return uzs / rate if uzs and rate else None


def receipt_usd(receipt, rates: Rates, billed=frozenset()) -> tuple[Decimal, Decimal] | None:
    """A material receipt in USD: (without VAT, its VAT), each line at its own VAT rate. Needs ``_receipts``'s
    annotations. A contractor in ``billed`` (it has service tariffs) is owed its services by the batches it
    bottled (tariffs.py): its acts entered as receipts don't count again."""
    services = receipt.supplier_id in billed
    if receipt.currency == "USD":
        gross = (receipt.in_currency or ZERO) - ((receipt.svc_in_currency or ZERO) if services else ZERO)
        vat = (receipt.vat_in_currency or ZERO) - ((receipt.svc_vat_in_currency or ZERO) if services else ZERO)
    else:
        rate = receipt.usd_rate or rates.on(receipt.date)
        amount = (receipt.amount_sum or ZERO) - ((receipt.svc_amount or ZERO) if services else ZERO)
        if not rate or not amount:
            return None
        vat = ((receipt.vat_sum or ZERO) - ((receipt.svc_vat or ZERO) if services else ZERO)) / rate
        gross = amount / rate
    return gross - vat, vat


def _vat_of(field: str, **extra):
    """The VAT in the lines' ``field`` (with VAT), each at its line's rate."""
    return Sum(
        ExpressionWrapper(
            F(f"lines__{field}") * F("lines__vat_rate") / (Value(100) + F("lines__vat_rate")),
            output_field=DecimalField(max_digits=24, decimal_places=6),
        ),
        **extra,
    )


SERVICE_LINES = Q(lines__material__kind="service")


def _receipts(start, end):
    return (
        MaterialReceipt.objects.posted()
        .filter(date__range=(start, end))
        .select_related("supplier__parent")
        .annotate(
            amount_sum=Sum("lines__amount"),
            in_currency=Sum("lines__currency_amount"),
            vat_sum=_vat_of("amount"),
            vat_in_currency=_vat_of("currency_amount"),
            svc_amount=Sum("lines__amount", filter=SERVICE_LINES),
            svc_in_currency=Sum("lines__currency_amount", filter=SERVICE_LINES),
            svc_vat=_vat_of("amount", filter=SERVICE_LINES),
            svc_vat_in_currency=_vat_of("currency_amount", filter=SERVICE_LINES),
        )  # fmt: skip
        .order_by("date", "pk")
    )


def _purchases(start, end):
    """Goods bought for resale (production.ProductPurchase): their supplier is owed them, as a material receipt."""
    from finance_saber.production.models import ProductPurchase

    return (
        ProductPurchase.objects.filter(is_cancelled=False, date__range=(start, end))
        .select_related("supplier__parent", "product").order_by("date", "pk")
    )  # fmt: skip


def documents(month: datetime.date, until: datetime.date | None = None) -> dict:
    """{company code: {kind: [debit, credit]}} in USD: the warehouse — shipments (debit), returns and material
    receipts without VAT (credit) — and the receipts' VAT (credit)."""
    start, end = month_span(month)
    end = min(end, until) if until else end  # up to a day of the month
    rates = Rates()
    rate = rates.on(end)
    found = defaultdict(lambda: {EntryKind.WAREHOUSE: [ZERO, ZERO], EntryKind.VAT: [ZERO, ZERO]})
    shipments = (
        ProductShipment.objects.posted()
        .filter(date__range=(start, end))
        .select_related("customer__parent")
        .annotate(amount_sum=Sum("lines__amount"))
    )
    transfer = _transfer_prices()
    for shipment in shipments:
        code = _key(shipment.customer)
        amount = _shipment_usd(shipment, code, transfer, rate) if code is not None else None
        if not amount:
            continue
        found[code][EntryKind.WAREHOUSE][1 if shipment.is_return else 0] += amount
    for purchase in _purchases(start, end):
        code = _key(purchase.supplier)
        rate_of_day = rates.on(purchase.date)
        if code is None or not rate_of_day:
            continue
        found[code][EntryKind.WAREHOUSE][1] += purchase.net / rate_of_day
        found[code][EntryKind.VAT][1] += purchase.vat / rate_of_day
    billed = _billed()
    for receipt in _receipts(start, end):
        code = _key(receipt.supplier)
        usd = receipt_usd(receipt, rates, billed) if code is not None else None
        if usd:
            found[code][EntryKind.WAREHOUSE][1] += usd[0]
            found[code][EntryKind.VAT][1] += usd[1]
    return found


CUSTOMS = "customs"  # landed_costs' key for the customs account (DtKtRow.collects_customs)


def landed_costs(month: datetime.date, until: datetime.date | None = None) -> dict:
    """{whose: {kind: USD}}: the month's landed costs. Those owed to a firm (by its row_key) are its services, or its
    VAT offset; the ГТД owed to no firm in particular — fee, duty, excise and VAT — are the customs account's
    (``CUSTOMS``): warehouse credit and VAT offset, as the workbook's «УГТК+СТК» row takes them from «Импорт»."""
    from finance_saber.production.landed import cost_in
    from finance_saber.production.models import LandedCost

    customs = {LandedCost.Kind.CUSTOMS_FEE, LandedCost.Kind.DUTY, LandedCost.Kind.EXCISE, LandedCost.Kind.IMPORT_VAT}
    start, end = month_span(month)
    end = min(end, until) if until else end  # up to a day of the month
    rates = Rates()
    found = defaultdict(lambda: defaultdict(lambda: ZERO))
    for cost in LandedCost.objects.filter(date__range=(start, end)).select_related("company__parent"):
        usd = cost_in(cost, rates)[1]
        if not usd:
            continue
        if cost.company_id:
            found[_key(cost.company)][EntryKind.SERVICES if cost.is_cost else EntryKind.VAT] += usd
        elif cost.kind in customs:
            found[CUSTOMS][EntryKind.WAREHOUSE if cost.is_cost else EntryKind.VAT] += usd
    return found


def _billed() -> set:
    """The contractors with service tariffs: the batches they bottle bill their services (service_bills)."""
    from finance_saber.production.tariffs import Tariffs

    return Tariffs().contractors()


def service_bills(month: datetime.date, until: datetime.date | None = None) -> dict:
    """{row key: {kind: USD}}: what the month's batches owe the contractors that bottled them, by their tariffs —
    the amount without VAT as services, the VAT as VAT offset."""
    from finance_saber.production.tariffs import run_bills

    start, end = month_span(month)
    end = min(end, until) if until else end  # up to a day of the month
    found = defaultdict(lambda: defaultdict(lambda: ZERO))
    for bill in run_bills(start, end, Rates()):
        key = _key(bill.run.contractor)
        if key is not None:
            found[key][EntryKind.SERVICES] += bill.net
            found[key][EntryKind.VAT] += bill.vat
    return found


def _system_agrees(loaded, services, system) -> Decimal | None:
    """Whether the system's warehouse (debit, credit) is the workbook's: the same net — the workbook nets a customer's
    returns into its debit — or the same debit with the system's receipts in the workbook's «Услуги» credit. The
    amount to take out of «Услуги» (0 if none), or None: they differ, and the workbook's figure stays the month's."""
    debit, credit = system
    if abs((debit - credit) - (loaded.debit - loaded.credit)) < CENT:
        return ZERO
    in_services = services.credit if services is not None and services.from_workbook else ZERO
    if abs(debit - loaded.debit) < CENT and not loaded.credit and credit and in_services >= credit - CENT:
        return credit
    return None


def assets_received(month: datetime.date) -> dict:
    """{«Дт-Кт» row pk: USD}: the fixed assets of the month's «ОС» register paid to that row that came in — the row is
    credited with them, so what was paid and what was received net off (a car paid by bank, then delivered)."""
    from django.db.models import Sum

    from finance_saber.reporting.models import FixedAssetLine

    rows = (
        FixedAssetLine.objects.filter(month=first_of(month), paid_from__isnull=False, added__gt=0)
        .values("paid_from").annotate(total=Sum("added"))
    )  # fmt: skip
    return {item["paid_from"]: item["total"] for item in rows}


def _month_lines(month, rows, entries, report=None) -> list[Line]:
    """Each row's movement in ``month`` (openings left at zero)."""
    report = report or turnover.build(month)
    cash = money(report)
    docs = documents(month)
    landed = landed_costs(month)
    bottled = service_bills(month)
    received = assets_received(month)
    due = None  # the month's excise on sales, for the excise account
    if any(row.collects_excise for row in rows):
        from finance_saber.production import excise

        due = excise.total(month)
    lines = []
    for row in rows:
        line = Line(row=row)
        sides = cash.get(row.source) if row.source else None
        if sides:
            for kind in MONEY_KINDS:
                line.debit[kind], line.credit[kind] = sides[kind]
        own = entries.get(row.pk, {})
        for kind, entry in own.items():
            if kind == EntryKind.FX:
                line.fx = entry.credit - entry.debit
            else:
                line.debit[kind] += entry.debit
                line.credit[kind] += entry.credit
        key = row_key(row)
        loaded = own.get(EntryKind.WAREHOUSE)
        if loaded is not None and loaded.from_workbook and key is not None and key in docs:
            line.workbook_warehouse = loaded.debit - loaded.credit
            moved = _system_agrees(loaded, own.get(EntryKind.SERVICES), docs[key][EntryKind.WAREHOUSE])
            if moved is not None:
                # The system's own shipments and receipts are the warehouse; the workbook's figure stays as a check.
                # Receipts the workbook put in «Услуги» (OU7's sugar) leave it, so nothing is credited twice.
                line.debit[EntryKind.WAREHOUSE] -= loaded.debit
                line.credit[EntryKind.WAREHOUSE] -= loaded.credit
                line.credit[EntryKind.SERVICES] -= moved
                line.workbook_services_moved = moved
                loaded = None
        if loaded is None and key is not None and key in docs:
            for kind, (debit, credit) in docs[key].items():  # the receipts' VAT with them (unless typed or loaded)
                if kind == EntryKind.VAT and EntryKind.VAT in own:
                    continue
                line.debit[kind] += debit
                line.credit[kind] += credit
            line.receipts_vat = docs[key][EntryKind.VAT][1] if EntryKind.VAT not in own else ZERO
            line.warehouse_from_system = True
        owed = defaultdict(lambda: ZERO)
        for whose in (key, CUSTOMS if row.collects_customs else None):
            for kind, usd in (landed.get(whose, {}) if whose is not None else {}).items():
                owed[kind] += usd
        for kind, usd in owed.items():
            if kind not in own:  # a typed (or loaded) entry of the kind replaces the system's
                line.credit[kind] += usd
                line.landed[kind] = usd
        for kind, usd in (bottled.get(key, {}) if key is not None else {}).items():
            if kind not in own:
                line.credit[kind] += usd
                line.bottling[kind] = usd
        if row.pk in received:  # fixed assets paid to it that came in: received, as «Услуги» credit
            typed = own.get(EntryKind.SERVICES)
            if typed is None or typed.from_workbook:  # the register replaces the workbook's figure, not a typed one
                # The workbook booked the same delivery itself — in «Услуги» (Cobalt) or «Склад» (a press-form on the
                # supplier's row): that much of its credit gives way to the register, so it isn't credited twice.
                left = received[row.pk]
                for kind, entry in ((EntryKind.SERVICES, typed), (EntryKind.WAREHOUSE, loaded)):
                    if entry is not None and entry.from_workbook and left > 0:
                        taken = min(entry.credit, left)
                        line.credit[kind] -= taken
                        left -= taken
                line.credit[EntryKind.SERVICES] += received[row.pk]
                line.assets_received = received[row.pk]
        if row.collects_excise and due is not None:
            typed = own.get(EntryKind.OTHER)
            if typed is None or typed.from_workbook:  # the system's excise replaces the workbook's, not a typed one
                if typed is not None:
                    line.debit[EntryKind.OTHER] -= typed.debit
                    line.credit[EntryKind.OTHER] -= typed.credit
                    line.workbook_excise = typed.credit - typed.debit
                line.credit[EntryKind.OTHER] += due
                line.excise = due
        lines.append(line)
    _collect_vat(lines)
    return lines


def _collect_vat(lines: list[Line]):
    """The VAT offset account takes the other side of every other row's VAT for the month."""
    accounts = [line for line in lines if line.row.collects_vat]
    if not accounts:
        return
    others = [line for line in lines if not line.row.collects_vat]
    debit = sum((line.credit[EntryKind.VAT] for line in others), ZERO)  # a firm's VAT offset is our VAT to offset
    credit = sum((line.debit[EntryKind.VAT] for line in others), ZERO)
    account = accounts[0]  # one account; another marked one would count the same VAT twice
    account.vat_from_rows = (debit, credit)
    account.debit[EntryKind.VAT] += debit
    account.credit[EntryKind.VAT] += credit


def _entries(month) -> dict:
    found = defaultdict(dict)
    for entry in DtKtEntry.objects.filter(month=month):
        found[entry.row_id][entry.kind] = entry
    return found


def start_month(rows) -> datetime.date | None:
    """Where counting starts for rows without their own first month: the earliest one."""
    months = [row.opening_month for row in rows if row.opening_month]
    return min(months) if months else None


@memoized
def build(month: datetime.date, report: turnover.Turnover | None = None) -> Report:
    """The month's «Дт-Кт»: every active row with its opening, movement and closing.

    The opening is carried from the first month on, so each earlier month is worked out too.
    """
    month = first_of(month)
    rows = list(DtKtRow.objects.filter(is_active=True).select_related("line", "company__parent"))
    start = start_month(rows) or month
    balance = {row.pk: ZERO for row in rows}
    current = min(start, month)
    lines = []
    while current <= month:
        counting = [row for row in rows if (row.opening_month or start) <= current]
        for row in counting:
            if (row.opening_month or start) == current:
                balance[row.pk] = row.opening
        this = _month_lines(current, counting, _entries(current), report if current == month else None)
        if current == month:
            lines = this
            for line in lines:
                line.opening = balance[line.row.pk]
            seen = {line.row.pk for line in lines}
            lines += [Line(row=row, counted=False) for row in rows if row.pk not in seen]
        else:
            for line in this:
                line.opening = balance[line.row.pk]
                balance[line.row.pk] = line.closing
        current = next_month(current)
    by_section = defaultdict(list)
    for line in sorted(lines, key=lambda line: (line.row.position, line.row.pk)):
        by_section[line.row.section].append(line)
    parts = [Part(section, label, by_section[section]) for section, label in Section.choices if by_section[section]]
    return Report(month, parts)


def history(row: DtKtRow, until: datetime.date) -> list[tuple[datetime.date, Line]]:
    """The row month by month from its first month to ``until``: [(month, line)]."""
    rows = list(DtKtRow.objects.filter(is_active=True))
    first = start_month(rows)
    start = row.opening_month or first or first_of(until)
    found, balance, current = [], row.opening, start
    while current <= first_of(until):
        if row.collects_vat:  # its VAT is every other row's: the month's rows are needed
            counting = [other for other in rows if (other.opening_month or first or current) <= current]
            if row not in counting:
                counting.append(row)
            line = next(line for line in _month_lines(current, counting, _entries(current)) if line.row == row)
        else:
            (line,) = _month_lines(current, [row], _entries(current))
        line.opening = balance
        balance = line.closing
        found.append((current, line))
        current = next_month(current)
    return found


@dataclass
class Document:
    date: datetime.date
    text: str
    debit: Decimal  # the warehouse, USD
    credit: Decimal
    url: str
    vat: Decimal = ZERO  # a receipt's VAT offset (credit), USD
    amount: Decimal | None = None  # as entered: UZS with VAT (a USD receipt: USD)
    currency: str = "UZS"
    rate: Decimal | None = None  # UZS per USD it was counted at


def documents_of(code, month: datetime.date) -> list[Document]:
    """The month's shipments, returns and material receipts of the companies with this code, in USD."""
    from django.urls import reverse
    from django.utils.translation import gettext as _

    start, end = month_span(month)
    rates = Rates()
    rate = rates.on(end)
    found = []
    shipments = (
        ProductShipment.objects.posted()
        .filter(date__range=(start, end))
        .select_related("customer__parent")
        .annotate(amount_sum=Sum("lines__amount"))
        .order_by("date", "pk")
    )
    transfer = _transfer_prices()
    for shipment in shipments:
        amount = _shipment_usd(shipment, code, transfer, rate) if _key(shipment.customer) == code else None
        if not amount:
            continue
        uzs = _shipment_amount(shipment, code, transfer)
        in_usd = rate is None or not uzs or abs(uzs / rate - amount) > Decimal("0.01")  # billed in dollars
        label = _("Return № %(number)s") if shipment.is_return else _("Shipment № %(number)s")
        found.append(Document(shipment.date, f"{label % {'number': shipment.number}} · {shipment.customer.name}",
                              ZERO if shipment.is_return else amount, amount if shipment.is_return else ZERO,
                              reverse("production:shipment_detail", args=[shipment.pk]),
                              amount=amount if in_usd else uzs, currency="USD" if in_usd else "UZS",
                              rate=None if in_usd else rate))  # fmt: skip
    for purchase in _purchases(start, end):
        rate_of_day = rates.on(purchase.date)
        if _key(purchase.supplier) != code or not rate_of_day:
            continue
        found.append(Document(purchase.date, _("Goods bought: %(product)s, %(quantity)s") % {
            "product": purchase.product, "quantity": purchase.quantity}, ZERO, purchase.net / rate_of_day,
            reverse("production:purchases"), vat=purchase.vat / rate_of_day, amount=purchase.amount,
            rate=rate_of_day))  # fmt: skip
    billed = _billed()
    for receipt in _receipts(start, end):
        usd = receipt_usd(receipt, rates, billed) if _key(receipt.supplier) == code else None
        if not usd:
            continue
        in_usd = receipt.currency == "USD"
        found.append(Document(receipt.date, _("Material receipt № %(number)s") % {"number": receipt.number}, ZERO,
                              usd[0], reverse("production:receipt", args=[receipt.pk]), vat=usd[1],
                              amount=receipt.in_currency if in_usd else receipt.amount_sum,
                              currency=receipt.currency if in_usd else "UZS",
                              rate=None if in_usd else receipt.usd_rate or rates.on(receipt.date)))  # fmt: skip
    from finance_saber.production.tariffs import run_bills

    for bill in run_bills(start, end, rates):
        if _key(bill.run.contractor) != code:
            continue
        run = bill.run
        label = _("Bottling: %(product)s, %(quantity)s") % {"product": run.product, "quantity": f"{run.quantity:g}"}
        found.append(Document(run.date, label, ZERO, bill.net, reverse("production:batch", args=[run.pk]),
                              vat=bill.vat))  # fmt: skip
    return sorted(found, key=lambda document: document.date)


@memoized
def on_day(day: datetime.date, report=None) -> list[Line]:
    """Each row on a day of a month not closed yet: the month's opening plus what the system has moved up to the day —
    money, shipments and receipts, landed costs, bottling. The month's typed or loaded entries count at its end (they
    are monthly figures), so a day shows the documents as they come in."""
    month = first_of(day)
    built = build(month, report)
    report = report or turnover.build(month)
    cash = money(report, until=day)
    docs = documents(month, until=day)
    landed = landed_costs(month, until=day)
    bottled = service_bills(month, until=day)
    lines = []
    for full in built.lines:
        row = full.row
        line = Line(row=row, opening=full.opening, counted=full.counted)
        sides = cash.get(row.source) if row.source else None
        if sides:
            for kind in MONEY_KINDS:
                line.debit[kind], line.credit[kind] = sides[kind]
        key = row_key(row)
        for found in (docs.get(key), landed.get(key), bottled.get(key)) if key is not None else ():
            for kind, value in (found or {}).items():
                if isinstance(value, list):
                    line.debit[kind] += value[0]
                    line.credit[kind] += value[1]
                else:
                    line.credit[kind] += value
        if row.collects_customs:
            for kind, value in landed.get(CUSTOMS, {}).items():
                line.credit[kind] += value
        lines.append(line)
    _collect_vat(lines)
    return lines
