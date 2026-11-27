"""The materials' month from «БАЛАНС» › «Зона сборки»: the opening on the 1st at its own price, the month's
receipts as Приход, the sheet's usage and corrections, and the count kept as the stock on its day."""

import datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest

from finance_saber.cashbook.models import Company, ExchangeRate
from finance_saber.production.models import Material, MaterialMove, MaterialReceipt, Product, ProductMove
from finance_saber.reporting import balance_opening, stock_zone

D = Decimal
OCTOBER = datetime.date(2026, 10, 1)
COUNT_DAY = datetime.date(2026, 10, 22)
GROUPS = ["Остаток на начало", "Приход.", "Приход прочие", "Расход.", "Расход прочие", "Остаток н-к"]


def zone_workbook(other_in=(0, 0)) -> BytesIO:
    """Two blocks, as the sheet: products, then materials; six groups (кол, цена, сумма) from column AM."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Зона сборки"
    first = 38  # AM, 0-based

    def header(row):
        values = [None] * (first + 18)
        for index, title in enumerate(GROUPS):
            values[first + index * 3] = title
        sheet.append(values)
        below = [None] * (first + 18)
        for index in range(6):
            below[first + index * 3 : first + index * 3 + 3] = ["кол", "цена", "сумма"]
        sheet.append(below)

    def item(number, code, name, groups):
        values = [number, code, None, name, "кг"] + [None] * (first - 5)
        for quantity, price in groups:
            values += [quantity, price, quantity * price]
        sheet.append(values)

    header(1)
    # 7 Energy: 500 cans at 0.25 on the 1st, 1 000 made at 0.28, 900 shipped (60 of them by the system), 600 left.
    item(1, "Энер450", "7 Energy", [(500, 0.25), (1000, 0.28), (0, 0), (900, 0), (0, 0), (600, 0)])
    sheet.append([])
    header(2)
    # Sugar: 1 000 kg at 0.80 on the 1st, 2 000 received (the system's receipt), 1 500 used, 100 written off:
    # 1 400 at the end; the count of the 22nd found 1 390.
    item(1, "Сахар", "Сахар", [(1000, 0.8), (2000, 0.75), other_in, (1500, 0), (100, 0), (1400, 0)])
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return buffer


@pytest.fixture
def books(db):
    ExchangeRate.objects.create(date=OCTOBER, rate=D(12000))
    sugar = Material.objects.create(name="Сахар-песок", unit="кг", report_code="Сахар")
    MaterialMove.objects.create(material=sugar, date=COUNT_DAY, kind=MaterialMove.Kind.OPENING, quantity=D(1390))
    receipt = MaterialReceipt.objects.create(supplier=Company.objects.create(name="RIAGRO"), number="1",
                                             date=datetime.date(2026, 10, 8))  # fmt: skip
    receipt.lines.create(material=sugar, quantity=D(2000), amount=D(18_000_000), vat_rate=D(0))
    receipt.rebuild_moves(before_opening=False)  # before the count: not stock yet
    return {"sugar": sugar, "receipt": receipt}


def stock(material, until=None):
    moves = MaterialMove.objects.posted().filter(material=material)
    if until:
        moves = moves.filter(date__lte=until)
    return sum((move.quantity for move in moves), D(0))


def test_the_month_starts_from_the_sheet_and_ends_at_the_count(books):
    sugar = books["sugar"]
    assert stock(sugar) == D(1390)  # the count only: the receipt is in it
    result = balance_opening.load(zone_workbook(), OCTOBER)
    assert result.saved and result.count_day == COUNT_DAY and result.cancelled == 1
    opening = MaterialMove.objects.posted().get(material=sugar, kind=MaterialMove.Kind.OPENING)
    assert (opening.date, opening.quantity, opening.price_usd) == (OCTOBER, D(1000), D("0.8"))
    assert MaterialMove.objects.posted().filter(material=sugar, kind=MaterialMove.Kind.RECEIPT).count() == 1
    (line,) = result.rows
    assert (line.out, line.other_out, line.gap) == (D(1500), D(100), D(-10))  # 1 400 by the sheet, 1 390 counted
    assert stock(sugar, COUNT_DAY) == D(1390) and stock(sugar) == D(1390)

    zone = stock_zone.build(OCTOBER)
    line = next(line for line in zone.materials.lines if line.item == sugar)
    assert (line.opening.quantity, line.opening.usd) == (D(1000), D(800))
    assert (line.income.quantity, line.income.usd) == (D(2000), D(1500))  # 18 000 000 UZS at 12 000
    assert line.outgo.quantity == D(1500) and line.other_out.quantity == D(110) and line.closing.quantity == D(1390)

    balance_opening.load(zone_workbook(), OCTOBER)  # again: replaced, not doubled
    assert stock(sugar) == D(1390)
    assert MaterialMove.objects.posted().filter(material=sugar, kind=MaterialMove.Kind.OPENING).count() == 1


def test_a_dry_run_changes_nothing(books):
    result = balance_opening.load(zone_workbook(), OCTOBER, dry_run=True)
    assert not result.saved and len(result.rows) == 1
    assert MaterialMove.objects.posted().get(material=books["sugar"], kind="opening").date == COUNT_DAY


def test_finished_goods_start_from_the_sheet_and_keep_the_systems_shipments(books):
    energy = Product.objects.create(name="7 Energy", volume=D("0.45"))
    ProductMove.objects.create(product=energy, date=datetime.date(2026, 10, 25), kind="opening", quantity=D(70))
    ProductMove.objects.create(product=energy, date=datetime.date(2026, 10, 27), kind="shipment", quantity=D(-60))
    result = balance_opening.load(zone_workbook(), OCTOBER)
    (line,) = result.products
    assert (line.opening, line.made, line.out) == (D(500), D(1000), D(840))  # 900 shipped, 60 by the system
    moves = ProductMove.objects.posted().filter(product=energy)
    assert sum((move.quantity for move in moves), D(0)) == D(600)  # the sheet's closing
    assert moves.get(kind="opening").date == OCTOBER  # the 25th's partial opening cancelled
    zone = stock_zone.build(OCTOBER)
    goods = next(line for line in zone.goods.lines if line.item == energy)
    assert (goods.opening.quantity, goods.opening.usd) == (D(500), D(125))
    assert (goods.income.quantity, goods.income.usd) == (D(1000), D(280))
    assert goods.outgo.quantity == D(900) and goods.closing.quantity == D(600)


def test_the_sheets_other_receipt_keeps_its_value_in_the_average(books):
    """«Приход прочие» brings the closing to 1C's value: 100 kg at 2.00 count in the average, as on the sheet."""
    balance_opening.load(zone_workbook(other_in=(100, 2.0)), OCTOBER)
    line = next(line for line in stock_zone.build(OCTOBER).materials.lines if line.item == books["sugar"])
    assert (line.other_in.quantity, line.other_in.usd) == (D(100), D(200))
    # (800 + 1 500 + 200) / (1 000 + 2 000 + 100): the sheet's own «Расход» price
    assert line.price == D(2500) / D(3100)
