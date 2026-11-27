"""A month's stock from «БАЛАНС» › «Зона сборки», materials and finished goods: the opening balance at its own price,
and the month's movements the system has no records of, so the stock report starts where the books kept before did.

The stock entered as an opening balance (a count, e.g. materials on 22.10, a few products on 25.10) is a day late in
the month — the workbook's «Остаток н-к», not its start. This puts it right, per item of each block:

* the opening on the month's first day: «Остаток на начало», quantity and price (``price_usd``);
* materials: the month's receipts are the system's own (local and import, Production › Material receipts); they now
  come after the opening, so they are stock — Приход;
* finished goods: «Приход.» is the month's production. Its batches on «Выпуск за день» are it — those loaded as
  history (no stock of their own) are entered as Приход at their batch cost; a product with no batch that month
  takes the sheet's «Приход.» at its cost there (``price_usd``);
* «Расход.» — materials used, goods shipped — less what the system has of it that month itself (the shipments
  entered from SmartUp). Materials used are what the month's batches on «Выпуск за день» (loaded as history) wrote
  off by their norms — production × norms, as the sheet works it out; the sheet's own figure only for a month without
  batches. And «Приход прочие» / «Расход прочие», the sheet's own corrections;
* these are dated the count's day (else the day before the system's first movement of the month), as adjustments;
* materials: what is left between that and the count is one more adjustment, «сверка с инвентаризацией», so the
  stock on the count's day is the count and everything after it is as it was. Finished goods have no full count:
  their month ends as the sheet's, plus what the system has besides.

The opening entries of the month this replaces are cancelled, not deleted (kept in the history, marked). Loading
again replaces what an earlier load wrote. Items the sheet doesn't have are left as they are.
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext as _

from finance_saber.production.models import MaterialMove, MaterialReceipt, ProductionRun, ProductMove, RunLine

from .balance_prices import CLOSING_HEADER, OPENING_HEADER, SHEET, Matcher, Row, WorkbookError

ZERO = Decimal(0)
QTY = Decimal("0.0001")
NOISE = Decimal("0.0001")  # the stock on the count's day is the count, to the quantity's last digit
SOURCE = "balance:{part}:{month:%Y-%m}:{item}"  # what a load wrote, to replace it next time
COUNT_MARK = "[→ «Зона сборки»]"  # ends the note of an opening entry a load cancelled
OPENING, USE, SHIP, MAKE, OTHER_IN, OTHER_OUT, RECONCILE = (
    "opening", "use", "ship", "make", "other-in", "other-out", "reconcile",
)  # fmt: skip
COLUMNS = ("opening", "income", "other_in", "outgo", "other_out", "closing")
PRODUCTS, MATERIALS = "products", "materials"
BLOCKS = {  # block: model, item field, the system's own kind for «Приход.» and «Расход.», what «Расход.» is
    MATERIALS: (MaterialMove, "material_id", None, MaterialMove.Kind.CONSUMPTION, USE),
    PRODUCTS: (ProductMove, "product_id", ProductMove.Kind.OUTPUT, ProductMove.Kind.SHIPMENT, SHIP),
}


def _number(value) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return ZERO
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return ZERO


@dataclass
class SheetItem:
    block: str
    number: int
    names: list
    cells: dict  # column: (quantity, price)
    item: object = None  # the Product or Material it is


@dataclass
class Line:
    """What a load did for one item."""

    sheet: SheetItem
    opening: Decimal
    made: Decimal = ZERO  # products: the month's production entered (the sheet's less the system's)
    out: Decimal = ZERO  # used or shipped, entered (the sheet's less the system's)
    other_in: Decimal = ZERO
    other_out: Decimal = ZERO
    gap: Decimal = ZERO  # materials: reconciled with the count


@dataclass
class Loaded:
    month: datetime.date
    count_day: datetime.date | None = None  # the materials' count
    lines: dict = field(default_factory=lambda: {MATERIALS: [], PRODUCTS: []})
    not_found: list = field(default_factory=list)
    duplicates: list = field(default_factory=list)  # (row left out, the row loaded for the same item)
    cancelled: int = 0
    receipts_rebuilt: int = 0
    saved: bool = False

    @property
    def rows(self) -> list:
        return self.lines[MATERIALS]

    @property
    def products(self) -> list:
        return self.lines[PRODUCTS]


def read(file) -> list[SheetItem]:
    """Both blocks: each row's six column groups (quantity, price)."""
    import openpyxl

    try:
        book = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # a broken or non-Excel file
        raise WorkbookError from error
    if SHEET not in book.sheetnames:
        raise WorkbookError
    rows = list(book[SHEET].iter_rows(max_col=70, values_only=True))
    headers = []
    for index, row in enumerate(rows):
        texts = [str(value).strip() if isinstance(value, str) else "" for value in row]
        if OPENING_HEADER in texts and CLOSING_HEADER in texts and index + 1 < len(rows):
            below = [str(value).strip().lower() if isinstance(value, str) else "" for value in rows[index + 1]]
            quantities = [position for position, text in enumerate(below) if text == "кол"]
            if len(quantities) >= 6:
                headers.append((index, quantities[:6]))
    if len(headers) < 2:
        raise WorkbookError
    found = []
    for number, (header, positions) in enumerate(headers[:2]):
        block = PRODUCTS if number == 0 else MATERIALS
        stop = headers[number + 1][0] if number + 1 < len(headers) else len(rows)
        for index in range(header + 2, stop):
            row = rows[index]
            numbered = isinstance(row[0], int | float) and not isinstance(row[0], bool)
            # A row without its «№» still counts when it has a code (the sheet leaves a few unnumbered).
            if not numbered and not str(row[1] or "").strip():
                continue
            # SmartUp name, warehouse name, code; in the materials block column C is the supplier, not a name.
            names = [str(row[3] or "").strip(), str(row[2] or "").strip() if block == PRODUCTS else "",
                     str(row[1] or "").strip()]  # fmt: skip
            if not any(names):
                continue
            cells = {column: (_number(row[position]), _number(row[position + 1]))
                     for column, position in zip(COLUMNS, positions, strict=True)}  # fmt: skip
            found.append(SheetItem(block, index + 1, names, cells))
    return found


def activity(entry: SheetItem) -> Decimal:
    """How much a sheet row has: its quantities, all columns."""
    return sum((quantity.copy_abs() for quantity, _price in entry.cells.values()), ZERO)


def _source(part, month, item_id) -> str:
    return SOURCE.format(part=part, month=month, item=item_id)


def load(file, month: datetime.date, user=None, dry_run: bool = False) -> Loaded:
    month = month.replace(day=1)
    end = (month + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)
    sheet = read(file)
    matcher = Matcher()
    result = Loaded(month=month)
    items = {MATERIALS: {}, PRODUCTS: {}}
    for entry in sheet:
        entry.item = matcher.find(Row(entry.block, entry.number, entry.names, "", ZERO, ZERO, ZERO))
        if entry.item is None:
            if any(quantity for quantity, _price in entry.cells.values()):
                result.not_found.append(entry)
            continue
        # An item matched by two rows (a 1/12 and a 1/24 pack, a can and a bottle of one taste): the busier row
        # is it; the other is listed, not loaded.
        other = items[entry.block].get(entry.item.pk)
        if other is not None and activity(other) >= activity(entry):
            if activity(entry):
                result.duplicates.append((entry, other))
            continue
        if other is not None and activity(other):
            result.duplicates.append((other, entry))
        items[entry.block][entry.item.pk] = entry

    with transaction.atomic():
        for block, (model, attr, made_kind, out_kind, out_part) in BLOCKS.items():
            model.objects.filter(source__startswith="balance:", date__range=(month, end)).delete()
            # The month's opening entries — still counting, or cancelled by an earlier load (marked so).
            counts = list(
                model.objects.filter(kind="opening", date__range=(month, end), **{f"{attr}__in": items[block]})
                .exclude(source__startswith="balance:")
                .filter(Q(is_cancelled=False) | Q(note__endswith=COUNT_MARK))
            )  # fmt: skip
            count_day = max((move.date for move in counts), default=None)
            counted = defaultdict(lambda: ZERO)
            for move in counts:
                counted[getattr(move, attr)] += move.quantity
                if not move.note.endswith(COUNT_MARK):
                    move.note = f"{move.note} {COUNT_MARK}".strip()[-255:]
                move.is_cancelled = True
            model.objects.bulk_update(counts, ["is_cancelled", "note"])
            result.cancelled += len(counts)
            # What the system itself has of «Приход.» and «Расход.» this month: not entered again.
            own = model.objects.posted().filter(date__range=(month, end)).exclude(source__startswith="balance:")
            first = own.exclude(kind="opening").order_by("date").values_list("date", flat=True).first()
            if block == MATERIALS and count_day:
                day = count_day
            else:
                day = first - datetime.timedelta(days=1) if first and first > month else month
            system_out, system_made = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
            for item_id, kind, quantity in own.filter(kind__in=[out_kind, made_kind or "-"]).values_list(
                attr, "kind", "quantity"
            ):
                (system_out if kind == out_kind else system_made)[item_id] += quantity.copy_abs()
            if block == MATERIALS:
                result.count_day = count_day
            history, made_here, run_days = defaultdict(list), {}, {}
            # «Приход/Расход прочие» typed on the report for the month: theirs, not the sheet's.
            typed = set(model.objects.filter(date__range=(month, end), source__startswith="zone:other-")
                        .values_list(attr, flat=True)) if block == PRODUCTS else set()  # fmt: skip
            if block == PRODUCTS:  # the month's batches on «Выпуск за день»
                for run in ProductionRun.objects.posted().filter(date__range=(month, end), quantity__gt=0):
                    if run.affects_stock:
                        made_here[run.product_id] = True  # its output is stock already
                    else:
                        history[run.product_id].append((run.pk, run.quantity))
                        run_days[run.pk] = run.date
            # Materials: what the month's batches loaded as history used by their norms is the month's «Расход»
            # (as the sheet works it out: production × norms), not the sheet's own figure.
            norms_used, by_norms = defaultdict(lambda: ZERO), False
            if block == MATERIALS:
                for material_id, consumed in RunLine.objects.filter(
                    run__status=ProductionRun.Status.POSTED, run__affects_stock=False, run__quantity__gt=0,
                    run__date__range=(month, end),
                ).values_list("material_id", "consumed"):  # fmt: skip
                    by_norms = True
                    norms_used[material_id] += consumed or ZERO
            note = _("«БАЛАНС» › «Зона сборки»")
            moves = []
            for item_id, entry in items[block].items():
                quantity, price = entry.cells["opening"]
                line = Line(entry, quantity)
                if quantity:
                    moves.append(model(**{attr: item_id}, date=month, kind="opening", quantity=quantity,
                                       price_usd=price or None, note=note, created_by=user,
                                       source=_source(OPENING, month, item_id)))  # fmt: skip
                sheet_out = norms_used[item_id] if by_norms else entry.cells["outgo"][0]
                line.out = max(sheet_out - system_out[item_id], ZERO)
                line.other_in, line.other_out = entry.cells["other_in"][0], entry.cells["other_out"][0]
                # «Приход прочие» carries its own value on the sheet (its price brings the closing to what 1C
                # values the stock at); «Расход прочие» leaves at the month's average.
                parts = [(out_part, -line.out, None), (OTHER_IN, line.other_in, entry.cells["other_in"][1] or None),
                         (OTHER_OUT, -line.other_out, None)]  # fmt: skip
                if block == PRODUCTS and history.get(item_id):
                    # The month's production is on «Выпуск за день» (batches loaded as history, no stock of their
                    # own): each is Приход, at its batch cost — the sheet's «Приход.» isn't entered as well.
                    for run_pk, made in history[item_id]:
                        line.made += made
                        moves.append(model(**{attr: item_id}, date=run_days[run_pk], kind="adjustment", quantity=made,
                                           note=note, created_by=user,
                                           source=f"{_source(MAKE, month, item_id)}:run{run_pk}"))  # fmt: skip
                elif block == PRODUCTS and not made_here.get(item_id):
                    made, cost = entry.cells["income"]
                    line.made = max(made - system_made[item_id], ZERO)
                    parts.append((MAKE, line.made, cost or None))
                for part, signed, unit in parts:
                    if item_id in typed and part in (OTHER_IN, OTHER_OUT):
                        continue
                    if signed:
                        moves.append(model(**{attr: item_id}, date=day, kind="adjustment", quantity=signed, note=note,
                                           price_usd=unit, created_by=user,
                                           source=_source(part, month, item_id)))  # fmt: skip
                result.lines[block].append(line)
            model.objects.bulk_create(moves)

            if block == MATERIALS:
                # The month's receipts come after the new opening now: they are stock (Приход).
                receipts = MaterialReceipt.objects.posted().filter(date__range=(month, end))
                for receipt in receipts:
                    receipt.rebuild_moves(before_opening=False)
                result.receipts_rebuilt = receipts.count()
                if count_day:  # what is left to the count, on its day: one adjustment, so the stock then is it
                    stock = defaultdict(lambda: ZERO)
                    for item_id, quantity in (
                        model.objects.posted()
                        .filter(**{f"{attr}__in": items[block]}, date__lte=count_day)
                        .values_list(attr, "quantity")
                    ):
                        stock[item_id] += quantity
                    gaps = []
                    for line in result.lines[block]:
                        item_id = line.sheet.item.pk  # not in the count: none was there
                        gap = (counted[item_id] - stock[item_id]).quantize(QTY, rounding=ROUND_HALF_UP)
                        if abs(gap) >= NOISE:  # less is the sheet's own rounding of computed quantities
                            line.gap = gap
                            gaps.append(model(**{attr: item_id}, date=count_day, kind="adjustment", quantity=gap,
                                              note=_("Reconciled with the count"), created_by=user,
                                              source=_source(RECONCILE, month, item_id)))  # fmt: skip
                    model.objects.bulk_create(gaps)
        if dry_run:
            transaction.set_rollback(True)
        else:
            result.saved = True
    return result
