"""A month's production from the old «БАЛАНС» workbook, as history batches.

Months produced before batches were entered here exist only in the workbook: sheet «Зона сборки»,
finished goods block, column «Приход.» (units produced that month, per product). Each becomes one
batch per product, dated the month's last day, marked as imported history:

* it doesn't move stock (affects_stock=False): the stock of that time is in the workbook already;
* it takes the product's current recipe (bottling and marking included), so production cost,
  margin and the stock report value it like any batch (costing.py: materials at the receipt
  prices of that time, services at that month's acts).

A product that already has batches entered in that month is left alone (they are the real ones);
loading again updates the month's imported batches. A closed month (Закрытие периода) is refused.
"""

import datetime
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction

from finance_saber.production import periods
from finance_saber.production.models import ProductionRun

from . import balance_prices

NOTE = "Из «БАЛАНС» (Зона сборки)"
OUTPUT_COLUMN = 1  # the second «кол» under the header: «Приход.» (the first is the opening)


@dataclass
class Row:
    number: int
    names: list
    quantity: int
    price: Decimal  # the workbook's production cost per unit, USD (shown for comparison)

    @property
    def label(self) -> str:
        return next((name for name in self.names if name), "")


@dataclass
class Result:
    created: list = field(default_factory=list)  # (product, units)
    updated: list = field(default_factory=list)  # (product, units)
    kept: list = field(default_factory=list)  # (product, units in the workbook): batches entered already
    not_found: list = field(default_factory=list)  # [Row]
    closed: bool = False

    @property
    def units(self) -> int:
        return sum(units for _product, units in self.created + self.updated)


def read(file) -> list[Row]:
    """The finished goods block's «Приход.» per product (rows with units only)."""
    import openpyxl

    try:
        book = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # a broken or non-Excel file
        raise balance_prices.WorkbookError from error
    if balance_prices.SHEET not in book.sheetnames:
        raise balance_prices.WorkbookError
    rows = list(book[balance_prices.SHEET].iter_rows(max_col=70, values_only=True))
    header = None
    for index, row in enumerate(rows):
        texts = [str(value).strip() if isinstance(value, str) else "" for value in row]
        if balance_prices.OPENING_HEADER in texts and index + 1 < len(rows):
            header = index
            break
    if header is None:
        raise balance_prices.WorkbookError
    below = [str(value).strip().lower() if isinstance(value, str) else "" for value in rows[header + 1]]
    quantities = [position for position, text in enumerate(below) if text == "кол"]
    if len(quantities) <= OUTPUT_COLUMN:
        raise balance_prices.WorkbookError
    column = quantities[OUTPUT_COLUMN]
    result = []
    for index in range(header + 2, len(rows)):
        row = rows[index]
        texts = [str(value).strip() if isinstance(value, str) else "" for value in row]
        if balance_prices.OPENING_HEADER in texts:
            break  # the materials block starts
        if not isinstance(row[0], int | float) or isinstance(row[0], bool):
            continue
        units = balance_prices._number(row[column])
        if units <= 0:
            continue
        names = [str(row[3] or "").strip(), str(row[2] or "").strip(), str(row[1] or "").strip()]
        price = balance_prices._number(row[column + 1]).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        result.append(Row(number=index + 1, names=names, quantity=int(units.to_integral_value()), price=price))
    return result


@transaction.atomic
def load(rows: list[Row], month: datetime.date, user=None) -> Result:
    """Create or update the month's history batches from the rows."""
    result = Result()
    first = month.replace(day=1)
    last = (first + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)
    if periods.is_closed(last):
        result.closed = True
        return result
    matcher = balance_prices.Matcher()
    units: dict = {}
    products = {}
    for row in rows:
        wanted = balance_prices.Row(block="products", number=row.number, names=row.names, unit="шт",
                                    quantity=Decimal(row.quantity), price=row.price, usd=Decimal(0))  # fmt: skip
        product = matcher.find(wanted)
        if product is None:
            result.not_found.append(row)
            continue
        units[product.pk] = units.get(product.pk, 0) + row.quantity  # two rows of one product: added up
        products[product.pk] = product
    month_runs = ProductionRun.objects.filter(date__gte=first, date__lte=last).exclude(
        status=ProductionRun.Status.CANCELLED
    )
    for product_id, quantity in units.items():
        product = products[product_id]
        runs = list(month_runs.filter(product=product))
        imported = [run for run in runs if run.note == NOTE and not run.affects_stock]
        if any(run not in imported for run in runs):
            result.kept.append((product, quantity))
            continue
        run = imported[0] if imported else None
        if run is None:
            run = ProductionRun.objects.create(
                date=last, product=product, quantity=quantity, affects_stock=False,
                status=ProductionRun.Status.POSTED, note=NOTE, created_by=user,
            )  # fmt: skip
            result.created.append((product, quantity))
        elif run.quantity != quantity:
            run.quantity = quantity
            run.save(update_fields=["quantity", "updated_at"])
            result.updated.append((product, quantity))
        else:
            continue
        run.rebuild_moves()  # its own copy of the recipe, and what it used by the norms (no stock moves)
    return result
