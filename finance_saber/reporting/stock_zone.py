"""«Зона сборки»: finished goods and materials by month, in quantity and USD.

For each product and material, as in the old workbook's sheet:

    opening → Приход → Приход прочие → Расход → Расход прочие → closing

* Finished goods: Приход is production — the batches on «Выпуск за день» — at its batch cost (costing.py);
  Расход is the month's sales, shipments net of customer returns; Приход прочие and Расход прочие are what is
  typed for them on the report (stock counts and write-offs count there too).
* Materials: Приход is receipts, at the delivery's price without VAT (offset, not a cost) plus its landed
  costs — transport, customs (production/landed.py) — in USD as invoiced, or its UZS at the receipt's rate,
  else the day's, as the workbook's «Местный» and «Импорт» sheets value them; Приход прочие is count
  surpluses; Расход is what production used; Расход прочие is write-offs and count shortages.

The first month's opening may come from «БАЛАНС» › «Зона сборки» (balance_opening.py) at its own price; what it
records besides shows in its columns: production at its cost as Приход, usage and shipments as Расход.

Everything that leaves is valued at the month's weighted average price, as in the workbook:
(opening value + Приход value) / (opening quantity + Приход quantity). What comes in without a price
of its own (a surplus, a delivery with no price) takes that average too, so the closing value is
always the closing quantity at that price.

Nothing here is entered twice: the quantities are the books' (production.MaterialMove / ProductMove,
with the opening balances entered on «Остатки продукции» and for materials), and the first month's
opening is valued with the prices the rest of the system uses — a material at its «Учётная цена»
(Material.price, on «Сырьё»), else its latest receipt; a product at its opening cost
(Product.opening_cost, on the products' opening balance page), else its latest batch cost. «БАЛАНС»
can fill both (balance_prices.py). Later months carry on from the month before. Nothing is stored:
the report is worked out from the records each time.
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Q

from finance_saber.core.memo import memoized
from finance_saber.production import costing, landed
from finance_saber.production.models import (
    Material,
    MaterialMove,
    MaterialReceiptLine,
    Product,
    ProductionRun,
    ProductMove,
)

ZERO = Decimal(0)
CENT = Decimal("0.01")

PRODUCTS, MATERIALS = "products", "materials"
# Column of each movement type (a stock count goes in or out by its sign).
COLUMNS = {
    PRODUCTS: {
        ProductMove.Kind.OUTPUT: "income",
        ProductMove.Kind.PURCHASE: "income",  # goods bought for resale, at their purchase price
        ProductMove.Kind.RETURN: "outgo",  # less: Расход is the month's sales, shipments net of returns
        ProductMove.Kind.SHIPMENT: "outgo",
        ProductMove.Kind.WRITE_OFF: "other_out",
    },
    MATERIALS: {
        MaterialMove.Kind.RECEIPT: "income",
        MaterialMove.Kind.CONSUMPTION: "outgo",
        MaterialMove.Kind.WRITE_OFF: "other_out",
    },
}
# The kinds behind each column, for the links to the movements page.
KINDS = {
    PRODUCTS: {"income": ["output", "purchase"], "other_in": ["adjustment"], "outgo": ["shipment", "return"],
               "other_out": ["write_off", "adjustment"]},
    MATERIALS: {"income": ["receipt"], "other_in": ["adjustment"], "outgo": ["consumption"],
                "other_out": ["write_off", "adjustment"]},
}  # fmt: skip


def month_span(month: datetime.date) -> tuple[datetime.date, datetime.date]:
    first = month.replace(day=1)
    return first, (first + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)


def next_month(month: datetime.date) -> datetime.date:
    return (month.replace(day=1) + datetime.timedelta(days=32)).replace(day=1)


@dataclass
class Cell:
    quantity: Decimal = ZERO
    usd: Decimal = ZERO

    @property
    def price(self) -> Decimal | None:
        return self.usd / self.quantity if self.quantity else None


@dataclass
class Line:
    item: object  # Product or Material
    target: str  # PRODUCTS or MATERIALS
    opening: Cell = field(default_factory=Cell)
    income: Cell = field(default_factory=Cell)
    other_in: Cell = field(default_factory=Cell)
    outgo: Cell = field(default_factory=Cell)
    other_out: Cell = field(default_factory=Cell)
    closing: Cell = field(default_factory=Cell)
    price: Decimal = ZERO  # the month's average price, USD per unit
    estimated: bool = False  # valued at a stand-in price (no opening value, a delivery without a price…)

    @property
    def unit(self) -> str:
        return self.item.unit if self.target == MATERIALS else "шт"

    @property
    def is_empty(self) -> bool:
        cells = (self.opening, self.income, self.other_in, self.outgo, self.other_out, self.closing)
        return all(not cell.quantity and not cell.usd for cell in cells)

    @property
    def cells(self) -> list[tuple[str, Cell]]:
        return [("opening", self.opening), ("income", self.income), ("other_in", self.other_in),
                ("outgo", self.outgo), ("other_out", self.other_out), ("closing", self.closing)]  # fmt: skip


@dataclass
class Block:
    target: str
    lines: list[Line]

    def total(self, column: str) -> Decimal:
        return sum((getattr(line, column).usd for line in self.lines), ZERO)

    @property
    def totals(self) -> dict:
        return {column: self.total(column) for column in ("opening", "income", "other_in", "outgo", "other_out",
                                                          "closing")}  # fmt: skip

    @property
    def units(self) -> dict:
        """{column: quantity}: finished goods only — all in units (cans); materials mix kg, l and pieces."""
        if self.target != PRODUCTS:
            return {}
        return {column: sum((getattr(line, column).quantity for line in self.lines), ZERO)
                for column in ("opening", "income", "other_in", "outgo", "other_out", "closing")}  # fmt: skip


@dataclass
class Zone:
    month: datetime.date
    start: datetime.date | None  # the first month the report is worked out for
    goods: Block
    materials: Block

    @property
    def has_opening(self) -> bool:
        return self.start is not None


class Prices:
    """The USD prices the report needs: production at batch cost, deliveries, stand-ins."""

    def __init__(self, materials_only: bool = False):
        self.book = costing.PriceBook()
        # Batch costs take the materials' monthly average from this report (material_averages): a report of
        # materials alone doesn't need them.
        costs = {} if materials_only else costing.all_batch_costs(self.book)
        self.units = costing.UnitCosts(costs)
        self.run_uzs = {pk: cost.per_unit for pk, cost in costs.items() if cost.per_unit is not None}
        # Services done by a contractor with a tariff: at the tariff, without VAT (tariffs.py).
        self.run_contractor = dict(ProductionRun.objects.filter(contractor__isnull=False)
                                   .values_list("pk", "contractor_id"))  # fmt: skip
        self.receipt_usd = {}
        extras = landed.allocate()
        for line in MaterialReceiptLine.objects.filter(receipt__is_cancelled=False, quantity__gt=0).select_related(
            "receipt"
        ):
            usd = receipt_line_usd(line, self.book, extras)
            if usd is not None:
                self.receipt_usd[line.pk] = usd / line.quantity

    def usd(self, uzs: Decimal | None, date) -> Decimal | None:
        rate = self.book.usd_rate(date)
        return uzs / rate if uzs is not None and rate else None

    def service(self, move: MaterialMove) -> Decimal | None:
        """A service used by a batch whose contractor has a tariff for it: per unit, USD without VAT."""
        if not move.run_id or move.material_id not in self.book.services:
            return None
        charge = self.book.tariffs.on(move.material_id, self.run_contractor.get(move.run_id), move.date)
        return charge.usd(charge.net, self.book.usd_rate(move.date)) if charge else None

    def output(self, move: ProductMove) -> Decimal | None:
        """A batch's cost per unit, in USD at the rate of its day."""
        return self.usd(self.run_uzs.get(move.run_id), move.date) if move.run_id else None

    def receipt(self, move: MaterialMove) -> Decimal | None:
        parts = move.source.split(":")
        if move.source.startswith("receipt:") and len(parts) == 3 and parts[2].isdigit():
            return self.receipt_usd.get(int(parts[2]))
        return None

    def opening(self, target: str, item_id: int, date) -> tuple[Decimal | None, bool]:
        """An item's price when the report starts, and whether it is its own (not a stand-in).

        A material: its «Учётная цена» (USD as typed, UZS at the day's rate), else its latest receipt.
        A product: its opening cost, else its latest batch cost (UnitCosts takes both in that order).
        """
        if target == MATERIALS:
            if item_id in self.book.standard_usd:
                return self.book.standard_usd[item_id], True
            if item_id in self.book.standard:
                return self.usd(self.book.standard[item_id], date), True
            return self.usd(self.book.at(item_id, date).value, date), False
        return self.usd(self.units.at(item_id, date).value, date), item_id in self.units.opening

    def stand_in(self, target: str, item_id: int, date) -> Decimal | None:
        return self.opening(target, item_id, date)[0]


TYPED_IN, TYPED_OUT = "zone:other-in:", "zone:other-out:"  # + month + product: typed on the report


def typed_others(month: datetime.date) -> dict:
    """{product id: (Приход прочие, Расход прочие)} typed for the month — on the report, or from «БАЛАНС»."""
    start, end = month_span(month)
    found = {}
    moves = ProductMove.objects.posted().filter(date__range=(start, end)).filter(
        Q(source__startswith=TYPED_IN) | Q(source__startswith=TYPED_OUT)
        | Q(source__startswith="balance:other-in:") | Q(source__startswith="balance:other-out:")
    )  # fmt: skip
    for move in moves:
        typed_in, typed_out = found.get(move.product_id, (ZERO, ZERO))
        if move.source.startswith((TYPED_IN, "balance:other-in:")):
            typed_in += move.quantity
        else:
            typed_out -= move.quantity
        found[move.product_id] = (typed_in, typed_out)
    return found


def save_others(month: datetime.date, values: dict, user=None) -> int:
    """Replace the month's typed «Приход прочие» / «Расход прочие» of these products: {id: (in, out)}.

    They are stock movements on the month's last day — Приход прочие an adjustment in, Расход прочие a write-off —
    valued at the month's average; what «БАЛАНС» loaded for them gives way (a later load leaves them alone).
    """
    from django.db import transaction

    start, end = month_span(month)
    changed = 0
    with transaction.atomic():
        for product_id, (typed_in, typed_out) in values.items():
            old = ProductMove.objects.filter(product_id=product_id, date__range=(start, end)).filter(
                Q(source__startswith=TYPED_IN) | Q(source__startswith=TYPED_OUT)
                | Q(source__startswith="balance:other-in:") | Q(source__startswith="balance:other-out:")
            )  # fmt: skip
            before = typed_others(month).get(product_id, (ZERO, ZERO))
            loaded = old.filter(source__startswith="balance:").exists()
            if (before[0], before[1]) == (typed_in, typed_out) and not loaded:
                continue
            old.delete()
            key = f"{month:%Y-%m}:{product_id}"
            if typed_in:
                ProductMove.objects.create(product_id=product_id, date=end, kind=ProductMove.Kind.ADJUSTMENT,
                                           quantity=typed_in, note="Приход прочие", created_by=user,
                                           source=f"{TYPED_IN}{key}")  # fmt: skip
            if typed_out:
                ProductMove.objects.create(product_id=product_id, date=end, kind=ProductMove.Kind.WRITE_OFF,
                                           quantity=-typed_out, note="Расход прочие", created_by=user,
                                           source=f"{TYPED_OUT}{key}")  # fmt: skip
            changed += 1
    return changed


def receipt_line_usd(line, book, extras) -> Decimal | None:
    """What a delivered line is worth in stock, USD: its amount without VAT, plus its landed costs."""
    receipt = line.receipt
    if receipt.currency == "USD":
        if not line.currency_amount:
            return None
        return line.currency_amount - line.currency_vat + extras.extra_usd(line.pk)
    if not line.amount:
        return None
    rate = receipt.usd_rate or book.usd_rate(receipt.date)
    return (line.net / rate + extras.extra_usd(line.pk)) if rate else None


def _start(month: datetime.date) -> datetime.date | None:
    """The month the report starts from: the month of the first stock movement."""
    firsts = [model.objects.posted().order_by("date").values_list("date", flat=True).first()
              for model in (MaterialMove, ProductMove)]  # fmt: skip
    firsts = [date for date in firsts if date]
    return min(firsts).replace(day=1) if firsts and min(firsts) <= month_span(month)[1] else None


def material_averages() -> dict:
    """{(material id, month): its average price that month, USD} — what the report values its Расход at, and
    production cost takes for a batch's materials (costing.py), as the sheet's «Зона сборки» does."""
    last = MaterialMove.objects.posted().order_by("-date").values_list("date", flat=True).first()
    found = {}
    if last is not None:
        build(last, prices=Prices(materials_only=True), targets=(MATERIALS,), averages=found)
    return found


@memoized
def _prices() -> Prices:
    """The price book, once per request when memoized (a report asks for products and for everything)."""
    return Prices()


@memoized
def build(month: datetime.date, prices=None, targets=(PRODUCTS, MATERIALS), averages: dict | None = None) -> Zone:
    month = month.replace(day=1)
    start = _start(month)
    if start is None:
        return Zone(month=month, start=None, goods=Block(PRODUCTS, []), materials=Block(MATERIALS, []))
    end = month_span(month)[1]
    prices = prices or _prices()
    items = {
        PRODUCTS: {product.pk: product for product in Product.objects.all()} if PRODUCTS in targets else {},
        MATERIALS: {material.pk: material for material in Material.objects.all()} if MATERIALS in targets else {},
    }
    models = {PRODUCTS: (ProductMove, "product_id"), MATERIALS: (MaterialMove, "material_id")}
    models = {target: models[target] for target in targets}
    # State per item: quantity, value, last price, whether estimated.
    state = {target: defaultdict(lambda: [ZERO, ZERO, None, False]) for target in items}
    for target, (model, attr) in models.items():
        # Opening of the first month: everything before it, plus the opening balances entered in it.
        quantities = defaultdict(lambda: ZERO)
        priced = defaultdict(lambda: [ZERO, ZERO])  # item: quantity and value of openings with their own price
        fields = [attr, "date", "kind", "quantity", "price_usd"]
        for move in model.objects.posted().filter(date__lte=month_span(start)[1]).values(*fields):
            if move["date"] < start or move["kind"] == "opening":
                if move.get("price_usd") is not None and move["kind"] == "opening":
                    priced[move[attr]][0] += move["quantity"]
                    priced[move[attr]][1] += move["quantity"] * move["price_usd"]
                else:
                    quantities[move[attr]] += move["quantity"]
        for item_id in set(quantities) | set(priced):
            quantity, own_quantity, own_value = quantities[item_id], *priced[item_id]
            price, own = prices.opening(target, item_id, start) if quantity else (None, True)
            total = quantity + own_quantity
            value = quantity * (price or ZERO) + own_value
            average = value / total if total else (price or (own_value / own_quantity if own_quantity else None))
            state[target][item_id] = [total, value, average, not own and bool(quantity)]

    # Movements of the months from the first one to this one.
    moves = {target: defaultdict(list) for target in items}
    for target, (model, _attr) in models.items():
        for move in model.objects.posted().filter(date__gte=start, date__lte=end).order_by("date", "pk"):
            if move.date < next_month(start) and move.kind == "opening":
                continue  # in the first month's opening already
            moves[target][move.date.replace(day=1)].append(move)

    current = start
    lines = {target: {} for target in items}
    while current <= month:
        for target, (_model, attr) in models.items():
            month_lines = {}
            for item_id, (quantity, value, price, estimated) in list(state[target].items()):
                line = Line(item=items[target].get(item_id), target=target, estimated=estimated)
                line.opening = Cell(quantity, value)
                line.price = price or ZERO
                month_lines[item_id] = line
            pending = defaultdict(list)  # item id: [(column, quantity, None)] priced at the average later
            priced_in = defaultdict(lambda: [ZERO, ZERO])  # item id: «Приход прочие» with its own value (the sheet's)
            for move in moves[target].get(current, []):
                item_id = getattr(move, attr)
                if item_id not in month_lines:
                    month_lines[item_id] = Line(item=items[target].get(item_id), target=target)
                line = month_lines[item_id]
                column = COLUMNS[target].get(move.kind)
                if move.source.startswith(("balance:use:", "balance:ship:")):
                    column = "outgo"  # used by the norms, or shipped, in the books kept before («Зона сборки»)
                elif move.source.startswith("balance:make:"):
                    column = "income"  # produced, at its cost there
                elif move.source.startswith("balance:other-in:") and move.price_usd is not None:
                    # The sheet's «Приход прочие» at its own value — negative too — counted in the month's average,
                    # as the sheet does ((opening + Приход + Приход прочие) / their quantity).
                    line.other_in.quantity += move.quantity
                    line.other_in.usd += move.quantity * move.price_usd
                    priced_in[item_id][0] += move.quantity
                    priced_in[item_id][1] += move.quantity * move.price_usd
                    continue
                elif move.source.startswith("balance:other-out:"):
                    pending[item_id].append(("other_out", -move.quantity))  # «Расход прочие» as the sheet signs it
                    continue
                if column is None:  # a stock count, or an opening balance entered later
                    column = "other_in" if move.quantity > 0 else "other_out"
                if column == "income" and move.quantity < 0:
                    column = "other_out"
                if target == MATERIALS and move.kind == MaterialMove.Kind.CONSUMPTION:
                    unit = prices.service(move)
                    if unit is not None:  # the contractor's work: done and used at once, at its tariff
                        quantity = move.quantity.copy_abs()
                        line.income.quantity += quantity
                        line.income.usd += quantity * unit
                        line.outgo.quantity += quantity
                        line.outgo.usd += quantity * unit
                        continue
                if target == PRODUCTS and move.kind == ProductMove.Kind.RETURN:
                    pending[item_id].append(("outgo", -move.quantity.copy_abs()))  # a return takes from the sales
                    continue
                if column == "income":
                    if move.price_usd is not None:
                        unit = move.price_usd
                    elif move.source.startswith("balance:make:") and ":run" in move.source:
                        # a batch on «Выпуск за день» loaded as history: at its batch cost
                        run_pk = move.source.rsplit(":run", 1)[-1]
                        unit = prices.usd(prices.run_uzs.get(int(run_pk)), move.date) if run_pk.isdigit() else None
                    else:
                        unit = prices.output(move) if target == PRODUCTS else prices.receipt(move)
                    if unit is None:
                        pending[item_id].append(("income", move.quantity))
                        line.estimated = True
                    else:
                        line.income.quantity += move.quantity
                        line.income.usd += move.quantity * unit
                else:
                    pending[item_id].append((column, move.quantity.copy_abs()))
            for item_id, line in month_lines.items():
                # The month's average: opening and priced deliveries; else the last known price.
                quantity = line.opening.quantity + line.income.quantity + priced_in[item_id][0]
                value = line.opening.usd + line.income.usd + priced_in[item_id][1]
                average = value / quantity if quantity > 0 and value else (line.price or None)
                if average is None:
                    average = prices.stand_in(target, item_id, current) or ZERO
                    if pending[item_id]:
                        line.estimated = True
                for column, amount in pending[item_id]:
                    cell = getattr(line, column)
                    cell.quantity += amount
                    cell.usd += amount * average
                line.price = average
                line.closing.quantity = (line.opening.quantity + line.income.quantity + line.other_in.quantity
                                         - line.outgo.quantity - line.other_out.quantity)  # fmt: skip
                line.closing.usd = (line.opening.usd + line.income.usd + line.other_in.usd
                                    - line.outgo.usd - line.other_out.usd)  # fmt: skip
                state[target][item_id] = [line.closing.quantity, line.closing.usd, average, line.estimated]
                if averages is not None and target == MATERIALS and average:
                    averages[(item_id, current)] = average
            lines[target] = month_lines
        current = next_month(current)

    def block(target):
        found = [line for line in lines[target].values() if line.item is not None and not line.is_empty]
        if target == PRODUCTS:
            found.sort(key=lambda line: (line.item.position, line.item.name))
        else:
            found.sort(key=lambda line: (line.item.kind, line.item.name))
        return Block(target, found)

    return Zone(
        month=month,
        start=start,
        goods=block(PRODUCTS),
        materials=block(MATERIALS),
    )


def money(value: Decimal | None) -> Decimal | None:
    return None if value is None else value.quantize(CENT, rounding=ROUND_HALF_UP)


# --- What each product's output cost, by kind of cost ---------------------------------------------

COST_PARTS = ("imported", "local", "unset", "bottling", "marking")


@dataclass
class ProductCost:
    """A product's batches of a month: units made, and their cost in USD by part.

    imported / local: materials by their origin (Material.origin; "unset" until it is chosen);
    bottling / marking: the services (Material.Kind.SERVICE: marking is the one named «Маркировка»).
    """

    product: Product
    units: Decimal = ZERO
    parts: dict = field(default_factory=lambda: dict.fromkeys(COST_PARTS, ZERO))
    estimated: bool = False  # some of it at a stand-in price (no receipt or act price for it)
    unknown: bool = False  # a material without any price: left out
    missing: set = field(default_factory=set)  # those materials

    @property
    def total(self) -> Decimal:
        return sum(self.parts.values(), ZERO)

    @property
    def per_unit(self) -> Decimal | None:
        return self.total / self.units if self.units else None

    @property
    def materials(self) -> Decimal:
        return self.parts["imported"] + self.parts["local"] + self.parts["unset"]


def part_of(material: Material) -> str:
    if material.kind == Material.Kind.SERVICE:
        return "marking" if "маркир" in material.name.lower() else "bottling"
    return {Material.Origin.IMPORT: "imported", Material.Origin.LOCAL: "local"}.get(material.origin, "unset")


def production_costs(month: datetime.date) -> list[ProductCost]:
    """Each product's batches posted in ``month``, their cost split into imported and local materials,
    bottling and marking, in USD at the rate of each batch's day (costing.py's batch cost)."""
    from finance_saber.production.models import ProductionRun

    start, end = month_span(month)
    runs = list(ProductionRun.objects.posted().filter(date__gte=start, date__lte=end).select_related("product"))
    book = costing.PriceBook()
    rows: dict[int, ProductCost] = {}
    for cost in costing.batch_costs(runs, book).values():
        run = cost.run
        row = rows.setdefault(run.product_id, ProductCost(product=run.product))
        row.units += run.quantity
        rate = book.usd_rate(run.date)
        if not rate:
            row.unknown = True
            continue
        for item in cost.materials:
            row.parts[part_of(item.line.material)] += item.amount / rate
            row.estimated |= not item.exact
            if not item.complete:
                row.unknown = True
                row.missing.add(item.line.material)
    return sorted(rows.values(), key=lambda row: (row.product.position, row.product.name))


def cost_totals(rows: list[ProductCost]) -> ProductCost:
    total = ProductCost(product=None)
    for row in rows:
        total.units += row.units
        for part in COST_PARTS:
            total.parts[part] += row.parts[part]
        total.estimated |= row.estimated
        total.unknown |= row.unknown
        total.missing |= row.missing
    return total


# --- One item's stock card -----------------------------------------------------------------------------------------


@dataclass
class CardMove:
    """A movement of the month on an item's card, with what it was and the stock after it."""

    move: object
    label: str
    document: str
    url: str
    balance: Decimal

    @property
    def income(self) -> Decimal | None:
        return self.move.quantity if self.move.quantity > 0 else None

    @property
    def outgo(self) -> Decimal | None:
        return -self.move.quantity if self.move.quantity < 0 else None


def _document(move, target: str) -> tuple[str, str, str]:
    """(what it is, its document, a link to it) for a movement on the card."""
    from django.urls import reverse
    from django.utils.translation import gettext as _

    source, label = move.source or "", move.get_kind_display()
    parts = source.split(":")
    if source.startswith("receipt:") and len(parts) == 3 and parts[1].isdigit():
        return label, move.note or _("Material receipt"), reverse("production:receipt", args=[int(parts[1])])
    if source.startswith("shipment:") and len(parts) == 3 and parts[1].isdigit():
        return label, move.note or _("Shipment"), reverse("production:shipment_detail", args=[int(parts[1])])
    if move.run_id:
        return label, str(move.run), reverse("production:batch", args=[move.run_id])
    if source.startswith("balance:make:") and ":run" in source:
        run = source.rsplit(":run", 1)[-1]
        return (
            _("Produced"),
            _("Batch (history)"),
            reverse("production:batch", args=[int(run)]) if run.isdigit() else "",
        )
    names = {"balance:opening:": _("Opening balance"), "balance:use:": _("Used (by the norms)"),
             "balance:ship:": _("Shipped"), "balance:make:": _("Produced"), "balance:other-in:": _("Other receipt"),
             "balance:other-out:": _("Other issue"), "balance:reconcile:": _("Reconciled with the count"),
             TYPED_IN: _("Other receipt"), TYPED_OUT: _("Other issue")}  # fmt: skip
    for prefix, name in names.items():
        if source.startswith(prefix):
            return name, move.note or "«БАЛАНС» › «Зона сборки»", ""
    return label, move.note, ""


@dataclass
class Card:
    target: str
    item: object
    month: datetime.date
    line: Line | None  # the month in the report
    moves: list
    stock: Decimal  # now, all movements
    lots: list  # materials: what is in stock, by delivery (first in, first out)


def card(target: str, item, month: datetime.date) -> Card:
    """An item's stock card for the month: the report's line, the month's movements with the stock after each,
    its stock now, and — a material — the deliveries it is in stock from."""
    from finance_saber.production import traceability

    month = month.replace(day=1)
    start, end = month_span(month)
    model, attr = (MaterialMove, "material") if target == MATERIALS else (ProductMove, "product")
    zone = build(month)
    block = zone.materials if target == MATERIALS else zone.goods
    line = next((line for line in block.lines if line.item.pk == item.pk), None)
    moves = (
        model.objects.posted().filter(**{attr: item}, date__range=(start, end))
        .exclude(kind="opening", date=start).select_related("run__product").order_by("date", "pk")
    )  # fmt: skip
    balance = line.opening.quantity if line else ZERO
    rows = []
    for move in moves:
        balance += move.quantity
        label, document, url = _document(move, target)
        rows.append(CardMove(move, label, document, url, balance))
    stock = sum((quantity for quantity in model.objects.posted().filter(**{attr: item})
                 .values_list("quantity", flat=True)), ZERO)  # fmt: skip
    lots = []
    if target == MATERIALS:
        lots = [lot for lot in traceability.trace([item.pk]).lots if lot.remaining > 0]
    return Card(target, item, month, line, rows, stock, lots)
