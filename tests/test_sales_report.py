"""«Продажа»: the month's sales by organisation — revenue (a group distributor at its transfer prices), cost at the
month's average, compensations, profit — and the checks; transfer prices in margin and «Дт-Кт»."""

import datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest
from django.urls import reverse

from finance_saber.cashbook.models import Company, ExchangeRate
from finance_saber.production import costing, shipment_import
from finance_saber.production.models import Product, ProductShipment, TransferPrice
from finance_saber.production.revenue import TransferPrices
from finance_saber.reporting import sales, stock_zone
from finance_saber.settlements import dtkt
from finance_saber.settlements.models import Compensation

D = Decimal
OCT = datetime.date(2026, 10, 1)


def ship(customer, product, day, units, amount, is_return=False, channel="Первичные отгрузки"):
    shipment = ProductShipment.objects.create(date=datetime.date(2026, 10, day), customer=customer,
                                              is_return=is_return, channel=channel, affects_stock=False)  # fmt: skip
    shipment.assign_number()
    shipment.lines.create(product=product, quantity=units, amount=D(amount))
    return shipment


@pytest.fixture
def month(db, monkeypatch):
    """The dollar at 12 000. Tea costs $0.30 a can this month, juice has no price. OU7 (code 82, with a shop of its
    own) is billed 9 000 a can of tea from October; Korzinka buys at SmartUp's amounts."""
    ExchangeRate.objects.create(date=OCT, rate=D(12000))
    tea = Product.objects.create(name="Т Чай", volume=D("0.45"))
    juice = Product.objects.create(name="Т Сок", volume=D("1"))
    ou7 = Company.objects.create(name="ООО OU7", inn="801", report_code=D(82))
    shop = Company.objects.create(name="Магазин OU7", inn="802", report_code=D(82))
    korzinka = Company.objects.create(name="Корзинка", inn="803")
    TransferPrice.objects.create(company=ou7, product=tea, price=D(9000), valid_from=OCT)
    ship(ou7, tea, 3, 100, 600_000)  # SmartUp: 6 000 a can; billed 9 000
    ship(shop, tea, 4, 50, 300_000)
    ship(shop, juice, 5, 10, 120_000)  # no transfer price for juice: SmartUp's amount, flagged
    ship(korzinka, tea, 6, 200, 2_688_000, channel="Key Account")
    ship(korzinka, tea, 7, 20, 268_800, is_return=True, channel="Key Account")
    Compensation.objects.create(month=OCT, company=korzinka, name="Корзинка", region="КА", omd=D(1_200_000))

    class Zone:
        goods = stock_zone.Block(stock_zone.PRODUCTS, [
            stock_zone.Line(item=tea, target=stock_zone.PRODUCTS, price=D("0.30"),
                            outgo=stock_zone.Cell(D(330), D(99))),
            stock_zone.Line(item=juice, target=stock_zone.PRODUCTS, outgo=stock_zone.Cell(D(10), D(0))),
        ])  # fmt: skip

    monkeypatch.setattr(stock_zone, "build", lambda *args, **kwargs: Zone())
    return {"tea": tea, "juice": juice, "ou7": ou7, "shop": shop, "korzinka": korzinka}


def test_a_group_distributor_is_billed_at_its_transfer_price(month):
    prices = TransferPrices()
    line = month["ou7"].product_shipments.get().lines.get()
    amount = prices.amount(line, line.shipment)
    assert amount.value == D(900_000) and amount.transfer
    juice = month["shop"].product_shipments.get(lines__product=month["juice"]).lines.get()
    juice_amount = prices.amount(juice, juice.shipment)
    assert juice_amount.value == D(120_000) and not juice_amount.transfer  # no price for it: SmartUp's amount
    korzinka = month["korzinka"].product_shipments.filter(is_return=False).get().lines.get()
    assert prices.amount(korzinka, korzinka.shipment).value == D(2_688_000)


def test_the_month_by_organisation(month):
    report = sales.build(OCT)
    ou7, korzinka = (
        next(org for org in report.organisations if org.key == key)
        for key in (D(82), ("company", month["korzinka"].pk))
    )
    # OU7 and its shop are one organisation: tea 150 cans at 9 000 = 1 350 000, juice at SmartUp's 120 000.
    assert ou7.figures.units == 160 and ou7.figures.gross == D(1_470_000) and ou7.transfer
    assert not ou7.figures.unpriced and not report.unpriced  # juice: SmartUp's amount, nothing to flag
    assert ou7.figures.revenue_vat == D("122.5")
    assert ou7.figures.revenue == D("109.375")  # less 12 % VAT
    assert ou7.figures.cost == D(45)  # 150 cans of tea at $0.30; juice has no cost
    assert ou7.figures.uncosted == 10
    # Korzinka: 200 sold, 20 returned; its compensation (1 200 000 = $100) comes off its margin.
    assert korzinka.figures.units == 180 and korzinka.figures.returned == 20
    assert korzinka.figures.gross == D(2_419_200) and korzinka.figures.cost == D(54)
    assert korzinka.compensation == D(100)
    assert korzinka.profit == korzinka.figures.margin - D(100)
    assert report.total.units == 340 and report.stock_issue == D(340) and not report.stock_difference
    assert [channel for channel, _figures in report.channels] == ["Key Account", "Первичные отгрузки"]
    assert [item.product for item in report.uncosted] == [month["juice"]]


def test_margin_and_dtkt_count_the_transfer_price(month):
    margins = costing.shipment_margins(ProductShipment.objects.filter(customer=month["ou7"]))
    assert margins[0].revenue == costing.without_vat(D(900_000))
    documents = dtkt.documents(OCT)
    assert documents[D(82)]["warehouse"][0] == D(1_470_000) / D(12000)


def test_the_page_its_excel_and_who_sees_it(client, finance, technologist, month):
    url = reverse("reporting:sales")
    client.force_login(technologist)
    assert client.get(url).status_code == 403
    client.force_login(finance)
    for view in ("organisations", "products", "channels"):
        page = client.get(url, {"month": "2026-10", "by": view})
        assert page.status_code == 200
    assert "ООО OU7" in client.get(url, {"month": "2026-10"}).content.decode()
    book = openpyxl.load_workbook(BytesIO(client.get(url, {"month": "2026-10", "export": "xlsx"}).content))
    assert len(book.sheetnames) == 3


def test_finance_keeps_the_transfer_prices(client, finance, technologist, month):
    url = reverse("production:transfer_prices")
    client.force_login(technologist)
    assert client.get(url).status_code == 403
    client.force_login(finance)
    assert "9 000" in client.get(url).content.decode() or "9\xa0000" in client.get(url).content.decode()
    data = {"company": month["ou7"].pk, "product": month["juice"].pk, "price": "15000", "valid_from": "2026-10-01",
            "note": ""}  # fmt: skip
    assert client.post(url, data).status_code == 302
    assert client.post(url, data).status_code == 200  # the same date again: an error
    price = TransferPrice.objects.get(product=month["juice"])
    client.post(reverse("production:transfer_price_delete", args=[price.pk]))
    assert not TransferPrice.objects.filter(product=month["juice"]).exists()


def test_the_smartup_report_without_a_project_column_is_read(db):
    """The layout «БАЛАНС» › «Конструктор отчетов» uses: Дата отгрузки, Организация, Тип оплаты, Клиент, ТМЦ, Тип цены,
    Цена, Количество, Сумма, Количество возврата — no «Название проекта»."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Организация:  BON NATURAL DRINK"])
    sheet.append(["Дата отгрузки", "Организация", "Тип оплаты", "Клиент", "ТМЦ", "Тип цены", "Цена с переоценкой",
                  "Количество", "Сумма", "Количество возврата"])  # fmt: skip
    sheet.append(["01.10.2026", "BON NATURAL DRINK", "Перечисление", "Магазин", "Т Чай", "21%", 7241.67, 1728,
                  12513605.76, None])  # fmt: skip
    data = BytesIO()
    book.save(data)
    data.seek(0)
    report = shipment_import.read_report(data)
    assert not report.errors and len(report.rows) == 1
    row = report.rows[0]
    assert (row.quantity, row.amount, row.channel) == (1728, D("12513605.76"), "")


def export_report():
    """The workbook's SmartUp layout with price lists: a Kyrgyz export line at $0.40 a can, a domestic one."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["Дата отгрузки:  01.10.2026-31.10.2026"])
    sheet.append(["Дата отгрузки", "Организация", "Тип оплаты", "Клиент", "ТМЦ", "Тип цены", "Цена с переоценкой",
                  "Количество", "Сумма", "Количество возврата"])  # fmt: skip
    sheet.append(["08.10.2026", "BON NATURAL DRINK", "Перечисление", "АБДУЛЛАЕВ (экспорт в РК)", "Т Чай",
                  "экспорт в Кыргызстан", 0.4, 13824, 66390534.144, None])  # fmt: skip
    sheet.append(["09.10.2026", "BON NATURAL DRINK", "Перечисление", "Корзинка", "Т Чай", "KORZINKA", 13440, 100,
                  1344000, None])  # fmt: skip
    data = BytesIO()
    book.save(data)
    data.seek(0)
    return data


def test_an_export_price_list_is_billed_in_dollars_without_vat(month):
    report = shipment_import.read_report(export_report())
    kyrgyz, korzinka = report.rows
    assert kyrgyz.is_export and kyrgyz.usd_amount == D("5529.6000")  # 13 824 × $0.40, not SmartUp's UZS
    assert not korzinka.is_export and korzinka.usd_amount is None
    abroad = Company.objects.create(name="АБДУЛЛАЕВ (экспорт в РК)", inn="809")
    shipment_import.remember_customer("АБДУЛЛАЕВ (экспорт в РК)", abroad)
    shipment_import.remember_customer("Корзинка", month["korzinka"])
    matching = shipment_import.match(report.rows)
    plan = shipment_import.load(shipment_import.plan(report.rows, matching, report.title))
    exported = ProductShipment.objects.get(customer=abroad)
    assert exported.is_export and exported.price_list == "экспорт в Кыргызстан"
    assert exported.lines.get().usd_amount == D("5529.6")
    assert plan.count("new") == 2
    # «Продажа»: the export counts its dollars, with no VAT; «Дт-Кт» takes the same dollars.
    org = next(org for org in sales.build(OCT).organisations if org.key == ("company", abroad.pk))
    assert org.figures.revenue_vat == D("5529.6") and org.figures.vat == 0 and org.figures.revenue == D("5529.6")
    assert dtkt.documents(OCT)[("company", abroad.pk)]["warehouse"][0] == D("5529.6")
    margin = costing.shipment_margins([exported])[0]
    assert margin.revenue == D("66390534.14")  # UZS, no VAT taken out
    # Loading the same report again changes nothing.
    again = shipment_import.plan(report.rows, shipment_import.match(report.rows), report.title)
    assert again.count("same") == 2


def test_an_organisation_is_named_as_its_dtkt_row(month):
    """The firm's name as «Дт-Кт» has it, the workbook's short name beside; a firm without a row: its head company."""
    from finance_saber.settlements.models import DtKtRow, Section

    row = DtKtRow.objects.create(section=Section.GROUP, name='ООО "OU7 DISTR"', short_name="OU7", company_code=D(82))
    report = sales.build(OCT)
    found = {org.key: org for org in report.organisations}
    ou7 = found[D(82)]
    assert (ou7.label, ou7.short, ou7.row) == ('ООО "OU7 DISTR"', "OU7", row)
    korzinka = found[("company", month["korzinka"].pk)]
    assert korzinka.label == "Корзинка" and korzinka.row is None
