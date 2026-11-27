"""«Зона сборки»: stock by month in quantity and USD, valued from the prices kept on the production pages."""

import datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance_saber.cashbook.models import ExchangeRate
from finance_saber.production.models import Material, MaterialMove, Product, ProductMove
from finance_saber.reporting import balance_prices, stock_zone

D = Decimal
OCT, NOV = datetime.date(2026, 10, 1), datetime.date(2026, 11, 1)


def day(number):
    return datetime.date(2026, 10, number)


@pytest.fixture
def stock(db, monkeypatch):
    """A drink and a flavouring: their opening prices (the product's opening cost, the material's
    «Учётная цена»), production, sales, receipts, use and write-offs in October."""
    ExchangeRate.objects.create(date=OCT, rate=D(12000))
    drink = Product.objects.create(name="Т Напиток", sales_name="Т Напиток 450 ML", volume=D("0.45"),
                                   opening_cost=D("0.25"))  # fmt: skip
    flavour = Material.objects.create(name="Natural Camomile Flavouring (Ар. Ромашка) 5.81176.042", unit="кг",
                                      price=D("0.8"), price_currency="USD")  # fmt: skip
    product_moves = [("opening", 100, 1), ("output", 200, 3), ("return", 10, 5), ("shipment", -250, 8),
                     ("write_off", -5, 9)]  # fmt: skip
    for kind, quantity, date in product_moves:
        ProductMove.objects.create(product=drink, kind=kind, quantity=D(quantity), date=day(date))
    for kind, quantity, date in [("opening", 1000, 1), ("receipt", 500, 2), ("consumption", -900, 3),
                                 ("adjustment", -10, 20)]:  # fmt: skip
        MaterialMove.objects.create(material=flavour, kind=kind, quantity=D(quantity), date=day(date))
    # Batch cost and delivery prices are costing.py's and the receipts' business: fixed here.
    monkeypatch.setattr(stock_zone.Prices, "output", lambda self, move: D("0.31"))
    monkeypatch.setattr(stock_zone.Prices, "receipt", lambda self, move: D("1.1"))
    return drink, flavour


def test_a_month_at_the_weighted_average(stock):
    zone = stock_zone.build(OCT)
    drink = zone.goods.lines[0]
    # (25 + 200 × 0.31) / 300 = 0.29: what left, and what came back, at that price
    assert drink.price == D("0.29")
    assert (drink.opening.usd, drink.income.usd, drink.other_in.usd) == (D(25), D(62), D(0))
    # Расход is the month's sales: 250 shipped less the 10 returned
    assert (drink.outgo.quantity, drink.outgo.usd, drink.other_out.usd) == (D(240), D("69.6"), D("1.45"))
    assert (drink.closing.quantity, drink.closing.usd) == (D(55), D("15.95"))
    flavour = zone.materials.lines[0]
    assert flavour.price == D("0.9")  # (800 + 500 × 1.1) / 1500
    assert (flavour.outgo.usd, flavour.other_out.usd, flavour.closing.quantity, flavour.closing.usd) == (
        D(810), D(9), D(590), D(531))  # fmt: skip
    assert zone.goods.total("closing") == D("15.95") and not drink.estimated


def test_the_next_month_carries_on(stock):
    zone = stock_zone.build(NOV)
    drink = zone.goods.lines[0]
    assert (drink.opening.quantity, drink.opening.usd, drink.closing.usd) == (D(55), D("15.95"), D("15.95"))
    assert zone.start == OCT


def workbook(product_name, material_names, made=0):
    """A «Зона сборки» sheet: the closing columns' title a column off, as in the real file."""
    book = openpyxl.Workbook()
    page = book.active
    page.title = "Зона сборки"

    def header():
        title = [None] * 56
        title[38], title[41], title[54] = "Остаток на начало", "Приход.", "Остаток н-к"
        page.append(title)
        quantities = [None] * 56
        for column in (38, 41, 44, 47, 50, 53):
            quantities[column], quantities[column + 1], quantities[column + 2] = "кол", "цена", "сумма"
        page.append(quantities)

    def row(number, name, quantity, price, output=0):
        values = [None] * 56
        values[0], values[1], values[3], values[4] = number, f"код{number}", name, "шт"
        values[41], values[42] = output, 0.27  # «Приход.»: units made that month, at their cost
        values[53], values[54], values[55] = quantity, price, quantity * price
        page.append(values)

    page.append([])
    header()
    row(1, product_name, 120, 0.3, made)
    page.append([None] * 56)  # totals line: no number
    header()
    for number, name in enumerate(material_names, start=1):
        row(number, name, 50, 2)
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return buffer


def test_prices_from_the_workbook_go_where_the_system_keeps_them(db):
    drink = Product.objects.create(name="Т Напиток", sales_name="Т Напиток 450 ML", volume=D("0.45"))
    flavour = Material.objects.create(name="Natural Camomile Flavouring (Ар. Ромашка) 5.81176.042", unit="кг")
    sugar = Material.objects.create(name="Сахар-песок", unit="кг", price=D(11000), price_currency="UZS")
    rows = balance_prices.read(workbook("Т Напиток 450 ML", ["Ар. Ромашка  К81176", "Сахар", "Нечто"]))
    result = balance_prices.apply(rows)
    drink.refresh_from_db(), flavour.refresh_from_db(), sugar.refresh_from_db()
    assert drink.opening_cost == D("0.3")  # by its sales name: the product's opening cost
    assert (flavour.price, flavour.price_currency) == (D(2), "USD")  # by the flavour code: «Учётная цена»
    assert (sugar.price, sugar.price_currency) == (D(11000), "UZS")  # had a price: left as it was
    assert [row.label for row in result.not_found] == ["Нечто"] and len(result.kept) == 1
    balance_prices.apply(rows, replace=True)
    sugar.refresh_from_db()
    assert (sugar.price, sugar.price_currency) == (D(2), "USD")


def test_the_pages_and_who_sees_them(client, finance, technologist, stock):
    drink, flavour = stock
    client.force_login(finance)
    page = client.get(reverse("reporting:stock_zone"), {"month": "2026-10"})
    assert page.status_code == 200 and "Т Напиток" in page.content.decode()
    assert "kind=" not in page.context["zone"].goods.lines[0].links["outgo"]  # shipments and returns
    assert "/production/batches/" in page.context["zone"].goods.lines[0].links["income"]
    xlsx = client.get(reverse("reporting:stock_zone"), {"month": "2026-10", "export": "xlsx"})
    assert xlsx["Content-Type"].startswith("application/vnd.openxmlformats")
    client.force_login(technologist)
    assert client.get(reverse("reporting:stock_zone")).status_code == 403


def test_the_upload_and_the_opening_cost_on_the_products_page(client, user, stock):
    drink, _flavour = stock
    client.force_login(user)  # a manager: changes materials and products, sees costs
    upload = SimpleUploadedFile("БАЛАНС 09 2026.xlsx", workbook("Т Напиток 450 ML", ["Нечто"]).getvalue())
    page = client.post(reverse("reporting:stock_prices"), {"month": "2026-10", "file": upload, "replace": "1"})
    assert page.status_code == 200 and "Нечто" in page.content.decode()
    drink.refresh_from_db()
    assert drink.opening_cost == D("0.3")
    form = client.get(reverse("production:product_opening")).context["form"]
    data = {"date": "2026-09-30", f"cost_{drink.pk}": "0.2777"}
    data |= {f"opening_{product.pk}": "" for product in form.products}
    client.post(reverse("production:product_opening"), data)
    drink.refresh_from_db()
    assert drink.opening_cost == D("0.2777")


def test_each_products_cost_by_imported_local_bottling_and_marking(client, user, db):
    """A batch of 1 000 cans: imported flavour, local sugar, bottling and marking, each with a receipt or act."""
    from finance_saber.cashbook.models import Company
    from finance_saber.production import services
    from finance_saber.production.models import MaterialReceipt

    ExchangeRate.objects.create(date=OCT, rate=D(10000))
    supplier = Company.objects.create(name="ООО Поставщик", inn="77")
    made = {
        "flavour": Material.objects.create(name="Т Ароматизатор", unit="кг", origin="import"),
        "sugar": Material.objects.create(name="Т Сахар", unit="кг", origin="local"),
        "bottling": Material.objects.create(name="Т Услуга Розлив 450", unit="шт", kind="service"),
        "marking": Material.objects.create(name="Т Маркировка", unit="шт", kind="service"),
    }
    # UZS per unit: flavour 100 000/kg, sugar 10 000/kg, bottling 400 a can, marking 100 a can
    for number, (key, quantity, amount) in enumerate(
        [("flavour", 10, 1_000_000), ("sugar", 100, 1_000_000), ("bottling", 1000, 400_000), ("marking", 1000, 100_000)]
    ):
        receipt = MaterialReceipt.objects.create(supplier=supplier, number=f"R{number}", date=day(1))
        receipt.lines.create(material=made[key], quantity=D(quantity), amount=D(amount), vat_rate=0)
        receipt.rebuild_moves()  # fmt: skip
    drink = Product.objects.create(name="Т Напиток", volume=D("0.45"))
    lines = [services.CalculationLine(material=made["flavour"], quantity_per_unit=D("0.001")),
             services.CalculationLine(material=made["sugar"], quantity_per_unit=D("0.05")),
             services.CalculationLine(material=made["bottling"], quantity_per_unit=D(1)),
             services.CalculationLine(material=made["marking"], quantity_per_unit=D(1))]  # fmt: skip
    services.save_calculation(day(2), drink, 1000, None, lines)
    row = stock_zone.production_costs(OCT)[0]
    # 1 kg flavour = 10 USD; 50 kg sugar = 50 USD; bottling 40 USD; marking 10 USD
    assert row.units == 1000 and row.parts == {"imported": D(10), "local": D(50), "unset": 0, "bottling": D(40),
                                               "marking": D(10)}  # fmt: skip
    assert row.total == D(110) and row.per_unit == D("0.11")
    client.force_login(user)
    page = client.post(reverse("production:material_origin"), {f"origin_{made['sugar'].pk}": "import"})
    made["sugar"].refresh_from_db()
    assert page.status_code == 302 and made["sugar"].origin == "import"


def test_a_months_production_from_the_workbook(client, user, db):
    from finance_saber.production.models import ClosedPeriod, ProductionRun
    from finance_saber.reporting import balance_output

    drink = Product.objects.create(name="Т Напиток", sales_name="Т Напиток 450 ML", volume=D("0.45"))
    sep = datetime.date(2026, 9, 1)
    rows = balance_output.read(workbook("Т Напиток 450 ML", [], made=5000))
    result = balance_output.load(rows, sep)
    run = ProductionRun.objects.get(product=drink)
    assert (run.date, run.quantity, run.affects_stock, run.is_posted) == (datetime.date(2026, 9, 30), 5000, False, True)
    assert result.units == 5000 and not ProductMove.objects.filter(run=run).exists()  # history: stock not moved
    again = balance_output.load(balance_output.read(workbook("Т Напиток 450 ML", [], made=5200)), sep)
    run.refresh_from_db()
    assert (len(again.created), len(again.updated), run.quantity, ProductionRun.objects.count()) == (0, 1, 5200, 1)
    assert stock_zone.production_costs(sep)[0].units == 5200
    # a month with batches entered here: those are the real ones
    ProductionRun.objects.create(date=datetime.date(2026, 8, 5), product=drink, quantity=10, status="posted")
    kept = balance_output.load(rows, datetime.date(2026, 8, 1))
    assert [product for product, _units in kept.kept] == [drink] and not kept.created
    ClosedPeriod.objects.create(closed_until=datetime.date(2026, 9, 30), note="Т закрыт")
    assert balance_output.load(rows, sep).closed
    client.force_login(user)
    upload = SimpleUploadedFile("БАЛАНС 10 2026.xlsx", workbook("Т Напиток 450 ML", [], made=700).getvalue())
    client.post(reverse("reporting:stock_output"), {"month": "2026-10", "file": upload})
    assert ProductionRun.objects.get(product=drink, date=datetime.date(2026, 10, 31)).quantity == 700


def test_the_reports_own_code_and_name_find_the_material(db):
    """«Код в отчёте» first (two rows can share a name: the Mojito cans), else «Название в отчёте»."""
    lime = Material.objects.create(name="Банки алюминевые Bfresh Lime 0,45л", unit="шт", report_code="БанкаЛайм")
    caramel = Material.objects.create(name="caramel color E 150/d", unit="кг", report_name="Карамельный колер Е150d")
    matcher = balance_prices.Matcher()

    def row(code, name):
        return balance_prices.Row(block="materials", number=1, names=[name, "", code], unit="", quantity=D(1),
                                  price=D(1), usd=D(1))  # fmt: skip

    assert matcher.find(row("БанкаЛайм ", "B Fresh лайм банка  0,450 л")) == lime
    assert matcher.find(row("БанкаМожитоЛайм", "B Fresh лайм банка  0,450 л")) is None  # not the same cans
    assert matcher.find(row("", "Карамельный колер  Е150d")) == caramel


def test_the_materials_excel_keeps_the_reports_code_and_name(client, user, db):
    from finance_saber.production import recipe_excel

    Material.objects.create(name="Т Сахар", unit="кг", report_code="Сахар", report_name="Сахар")
    sheet = recipe_excel.material_sheet()
    assert "Код в отчёте" in [str(header) for header in sheet.headers] or "Code in the report" in sheet.headers
    row = next(row for row in sheet.rows if row[0] == "Т Сахар")
    assert "Сахар" in row


def test_other_receipt_and_issue_are_typed_on_the_report(client, superuser, stock):
    drink = stock[0]
    client.force_login(superuser)
    page = client.get(reverse("reporting:stock_zone"), {"month": "2026-10", "edit": "others"})
    assert page.status_code == 200 and page.context["editing"] and f'name="in-{drink.pk}"' in page.content.decode()
    saved = client.post(reverse("reporting:stock_others"), {"month": "2026-10", f"in-{drink.pk}": "20",
                                                            f"out-{drink.pk}": "7,5"})  # fmt: skip
    assert saved.status_code == 302
    line = stock_zone.build(OCT).goods.lines[0]
    assert line.other_in.quantity == D(20) and line.other_out.quantity == D("12.5")  # 7.5 typed + the 5 written off
    assert stock_zone.typed_others(OCT)[drink.pk] == (D(20), D("7.5"))
    client.post(reverse("reporting:stock_others"), {"month": "2026-10", f"in-{drink.pk}": "", f"out-{drink.pk}": ""})
    assert drink.pk not in stock_zone.typed_others(OCT)
    refused = client.post(reverse("reporting:stock_others"), {"month": "2026-10", f"in-{drink.pk}": "-3"})
    assert refused.status_code == 302 and drink.pk not in stock_zone.typed_others(OCT)


def test_a_name_opens_its_stock_card(client, superuser, stock):
    drink, flavour = stock
    client.force_login(superuser)
    report = client.get(reverse("reporting:stock_zone"), {"month": "2026-10"}).content.decode()
    card_url = reverse("reporting:stock_card", args=["materials", flavour.pk])
    assert card_url in report
    page = client.get(card_url, {"month": "2026-10"})
    card = page.context["card"]
    assert page.status_code == 200 and card.stock == D(590) and card.line.closing.quantity == D(590)
    # the month's movements after the opening, each with the stock after it
    assert [row.balance for row in card.moves] == [D(1500), D(600), D(590)]
    goods = client.get(reverse("reporting:stock_card", args=["products", drink.pk]), {"month": "2026-10"})
    assert goods.status_code == 200 and goods.context["card"].moves[-1].balance == D(55)
    assert client.get(reverse("reporting:stock_card", args=["nothing", 1])).status_code == 404


def test_finished_goods_show_their_units_in_total(client, finance, stock):
    """Finished goods are all cans: the block adds their units up (sold: 250 shipped less 10 returned), materials,
    in kg, l and pieces, don't."""
    zone = stock_zone.build(OCT)
    assert zone.goods.units["outgo"] == sum((line.outgo.quantity for line in zone.goods.lines), D(0))
    assert zone.materials.units == {}
    client.force_login(finance)
    page = client.get(reverse("reporting:stock_zone"), {"month": "2026-10"}).content.decode()
    assert reverse("reporting:sales") in page
