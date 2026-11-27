"""Landed cost of imports: transport, customs and the like shared out among a receipt's lines, so a can costs what it
took to bring it in — as the «Импорт» sheet — and the costs owed to a carrier or the customs in «Дт-Кт»."""

import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from finance_saber.cashbook.models import Company, ExchangeRate
from finance_saber.production import costing, landed
from finance_saber.production.models import LandedCost, LandedRule, Material, MaterialReceipt
from finance_saber.settlements import dtkt
from finance_saber.settlements.models import DtKtEntry, DtKtRow, EntryKind, Section

D = Decimal
DAY = datetime.date(2026, 10, 8)
OCTOBER = datetime.date(2026, 10, 1)


@pytest.fixture
def imported(db):
    """Cans from Kazakhstan, invoiced in USD at 12 000: lime 145 236 × 0.1154 and garnet 134 064 × 0.1154."""
    ExchangeRate.objects.create(date=datetime.date(2026, 10, 1), rate=D(12000))
    supplier = Company.objects.create(name="Казалпак", report_code=D(140))
    lime = Material.objects.create(name="Банка Лайм", unit="шт", kind=Material.Kind.PACKAGING)
    garnet = Material.objects.create(name="Банка Анор", unit="шт", kind=Material.Kind.PACKAGING)
    receipt = MaterialReceipt.objects.create(supplier=supplier, number="KZ-1", date=DAY, currency="USD", rate=D(12000))
    receipt.lines.create(material=lime, quantity=D(145236), currency_amount=D("16758.78"),
                         amount=D("201105360.00"), vat_rate=0)  # fmt: skip
    receipt.lines.create(material=garnet, quantity=D(134064), currency_amount=D("15469.64"),
                         amount=D("185635680.00"), vat_rate=0)  # fmt: skip
    receipt.rebuild_moves()
    carrier = Company.objects.create(name="Trans Cargo", report_code=D(145))
    return {"receipt": receipt, "lime": lime, "garnet": garnet, "carrier": carrier}


def cost(receipt, kind, amount, currency="USD", basis=LandedCost.Basis.VALUE, company=None):
    item = LandedCost.objects.create(date=DAY, kind=kind, amount=D(amount), currency=currency, basis=basis,
                                     company=company, gtd_number="27014/08.10.2026/0017167")  # fmt: skip
    item.receipts.add(receipt)
    return item


def test_a_cost_is_shared_out_by_value_or_quantity_to_the_tiyin(imported):
    receipt = imported["receipt"]
    lime, garnet = receipt.lines.order_by("pk")
    cost(receipt, LandedCost.Kind.TRANSPORT_IMPORT, "1000")  # 12 000 000 UZS, by value
    cost(receipt, LandedCost.Kind.TRANSPORT_LOCAL, "279300", currency="UZS", basis=LandedCost.Basis.QUANTITY)
    found = landed.allocate()
    transport = (
        found.uzs[lime.pk][LandedCost.Kind.TRANSPORT_IMPORT],
        found.uzs[garnet.pk][LandedCost.Kind.TRANSPORT_IMPORT],
    )
    assert sum(transport) == D(12_000_000) and transport[0] == D("6240000.60")  # 201.1 / 386.7 of it
    local = found.uzs[lime.pk][LandedCost.Kind.TRANSPORT_LOCAL], found.uzs[garnet.pk][LandedCost.Kind.TRANSPORT_LOCAL]
    assert sum(local) == D(279300) and local[0] == D(145236)  # 1 sum a can
    assert found.usd[lime.pk][LandedCost.Kind.TRANSPORT_IMPORT] == D("520.00")


def test_the_import_vat_is_no_cost_and_a_can_costs_its_landed_price(imported):
    receipt = imported["receipt"]
    lime = receipt.lines.order_by("pk").first()
    cost(receipt, LandedCost.Kind.DUTY, "1000")
    cost(receipt, LandedCost.Kind.IMPORT_VAT, "5000")  # offset, not a cost
    found = landed.allocate()
    assert found.extra(lime.pk) == D("6240000.60") and found.vat_uzs[lime.pk] > 0
    book = costing.PriceBook()
    assert book.by_line[lime.pk] == (lime.amount + D("6240000.60")) / lime.quantity

    report = landed.report(OCTOBER)
    row = next(row for row in report.rows if row.line.pk == lime.pk)
    assert report.kinds == [LandedCost.Kind.DUTY] and row.invoice_usd == D("16758.78")
    assert row.unit_usd.quantize(D("0.0001")) == ((D("16758.78") + row.costs_usd[LandedCost.Kind.DUTY]) /
                                                  lime.quantity).quantize(D("0.0001"))  # fmt: skip
    assert report.import_vat_uzs == D(60_000_000)


def test_dtkt_credits_the_firm_owed_and_the_customs_vat_is_offset(imported):
    carrier = imported["carrier"]
    row = DtKtRow.objects.create(section=Section.OTHER, name="Trans Cargo", company_code=D(145), opening_month=OCTOBER)
    cost(imported["receipt"], LandedCost.Kind.TRANSPORT_IMPORT, "800", company=carrier)
    cost(imported["receipt"], LandedCost.Kind.IMPORT_VAT, "300", company=carrier)
    line = next(line for line in dtkt.build(OCTOBER).lines if line.row == row)
    assert line.credit[EntryKind.SERVICES] == D(800) and line.credit[EntryKind.VAT] == D(300)
    assert line.landed == {EntryKind.SERVICES: D(800), EntryKind.VAT: D(300)}
    DtKtEntry.objects.create(row=row, month=OCTOBER, kind=EntryKind.SERVICES, credit=D(750))  # from 1C: it wins
    line = next(line for line in dtkt.build(OCTOBER).lines if line.row == row)
    assert line.credit[EntryKind.SERVICES] == D(750) and EntryKind.SERVICES not in line.landed


def test_the_pages(client, technologist, imported):
    client.force_login(technologist)
    receipt = imported["receipt"]
    add = reverse("production:landed_cost_add")
    assert client.get(add, {"receipt": receipt.pk}).status_code == 200
    rows = {"rows-TOTAL_FORMS": "3", "rows-INITIAL_FORMS": "0", "rows-MIN_NUM_FORMS": "0", "rows-MAX_NUM_FORMS": "30",
            "rows-0-kind": "duty", "rows-0-amount": "1 000", "rows-0-currency": "USD", "rows-0-basis": "value",
            "rows-1-kind": "transport_local", "rows-1-amount": "279 300", "rows-1-currency": "UZS",
            "rows-1-basis": "quantity", "rows-2-kind": "", "rows-2-amount": "", "rows-2-currency": "USD",
            "rows-2-basis": "value"}  # fmt: skip
    head = {"head-date": "2026-10-09", "head-rate": "", "head-gtd_number": "27014/09.10.2026/0017206",
            "head-gtd_date": "2026-10-09", "head-receipts": [receipt.pk]}  # fmt: skip
    saved = client.post(f"{add}?next=/production/materials/receipts/{receipt.pk}/", {**head, **rows})
    assert saved.status_code == 302 and saved["Location"].endswith(f"/receipts/{receipt.pk}/")
    assert LandedCost.objects.count() == 2  # two rows typed at once, the empty one skipped
    LandedCost.objects.filter(kind="transport_local").delete()
    item = LandedCost.objects.get()
    assert item.rate is None and list(item.receipts.all()) == [receipt]
    assert item.gtd_number == "27014/09.10.2026/0017206"
    edit = client.get(reverse("production:landed_cost", args=[item.pk]))
    assert edit.status_code == 200 and len(edit.context["rows"].forms) == 1
    assert str(receipt.pk) in edit.context["landed_data"]["receipts"]
    page = client.get(reverse("production:receipt", args=[receipt.pk]))
    assert page.status_code == 200 and page.context["costs"] == [item] and page.context["extras_total"] == D(12_000_000)
    report = client.get(reverse("production:landed"), {"month": "2026-10"})
    assert report.status_code == 200 and len(report.context["report"].rows) == 2
    export = client.get(reverse("production:landed"), {"month": "2026-10", "export": "xlsx"})
    assert export["Content-Type"].startswith("application/vnd.openxmlformats")
    assert client.post(reverse("production:landed_cost_delete", args=[item.pk])).status_code == 302
    assert not LandedCost.objects.exists()


def import_workbook():
    """The «Импорт» sheet: rate in D1, cost totals in row 1, headings in row 2, the ГТД list from column Y."""
    from io import BytesIO

    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Импорт"
    sheet.append(
        [
            0,
            "№",
            "Код",
            12000,
            "Name in Russian",
            None,
            "Инвойс",
            None,
            None,
            None,
            None,
            0,
            0,
            0,
            1000,
            None,
            0,
            100,
            0,
            0,
        ]
    )  # fmt: skip — transport 1 000 USD, services 100 USD
    sheet.append([None] * 6 + ["Кол-во", "Цена", "Сумма", "вес ед. (кг)", "Общий вес брутто", "Комиссия",
                               "Авиа келган", "Прочие", "Транс имп", "Ставка таможенный оформление", "Там.пер. ГТД",
                               "Дек/сер/и дурги услуги", "Там НАЛ", "Транс мест", "Итого", "С/С"])  # fmt: skip
    sheet.append(["Болл", None, "Нечто", None, "Ничего"] + [None] * 20 + ["Сбор", "Пошлина", "Аксиз ", "НДС"])
    sheet.append(["Казалпак", None, "БанкаЛайм", None, "Банка Лайм", None, 100000, 0.1, 10000] + [None] * 11
                 + [11000, 0.11, None, None, "27014/08.10.2026/0017167", 600000, None, None, 1200000])  # fmt: skip
    sheet.append(["Казалпак", None, "БанкаАнор", None, "Банка Анор", None, 50000, 0.1, 5000])
    sheet.append([None] * 4 + ["Итог", None, None, None, 15000] + [None] * 11 + [16100])
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return buffer


def test_the_import_sheet_loads_receipts_costs_and_the_gtd(db):
    from finance_saber.production import import_sheet

    ExchangeRate.objects.create(date=datetime.date(2026, 10, 1), rate=D(12000))
    lime = Material.objects.create(name="Банка Лайм", unit="шт", report_code="БанкаЛайм")
    garnet = Material.objects.create(name="Банка Анор", unit="шт", report_code="БанкаАнор")
    DtKtRow.objects.create(section=Section.IMPORT, name="KAZALPAK LLP", short_name="Казалпак")
    LandedRule.objects.update(is_active=False)  # here the sheet's row 1 is loaded; from «Оборот» below
    result = import_sheet.load(import_workbook(), OCTOBER)
    assert result.saved and result.created_suppliers == ["KAZALPAK LLP"] and result.sheet_total == D(16100)
    (receipt,) = result.receipts
    assert receipt.supplier.name == "KAZALPAK LLP" and receipt.currency == "USD" and receipt.rate == D(12000)
    assert receipt.date == datetime.date(2026, 10, 8)  # the month's last ГТД
    assert {line.material: line.currency_amount for line in receipt.lines.all()} == {lime: D(10000), garnet: D(5000)}
    kinds = sorted(LandedCost.objects.values_list("kind", flat=True))
    assert kinds == sorted(["transport_in", "broker", "customs_fee", "import_vat"])
    assert LandedCost.objects.get(kind="customs_fee").gtd_number == "27014/08.10.2026/0017167"

    row = next(row for row in landed.report(OCTOBER).rows if row.line.material == lime)
    # 10 000 + 2/3 of (1 000 + 100 + 600 000 / 12 000) = 10 766.67 USD for 100 000 cans
    assert row.unit_usd.quantize(D("0.0001")) == D("0.1077")

    import_sheet.load(import_workbook(), OCTOBER)  # again: replaced, not doubled
    assert MaterialReceipt.objects.count() == 1 and LandedCost.objects.count() == 4


def test_the_import_page(client, technologist, db):
    from django.core.files.uploadedfile import SimpleUploadedFile

    ExchangeRate.objects.create(date=datetime.date(2026, 10, 1), rate=D(12000))
    Material.objects.create(name="Банка Лайм", unit="шт", report_code="БанкаЛайм")
    Material.objects.create(name="Банка Анор", unit="шт", report_code="БанкаАнор")
    client.force_login(technologist)
    url = reverse("production:landed_import")
    assert client.get(url, {"month": "2026-10"}).status_code == 200
    upload = SimpleUploadedFile("balance.xlsx", import_workbook().getvalue())
    page = client.post(url, {"file": upload, "month": "2026-10"})
    assert page.status_code == 200 and page.context["result"].saved and len(page.context["rows"]) == 2
    assert page.context["rows"][0][1] == D("0.11")  # beside the sheet's «С/С»


def test_a_row_paid_by_a_report_line_takes_its_firms_receipts_as_warehouse(imported):
    """«Казалпак» in «Дт-Кт»: its money is a report line, its warehouse its firm's import receipts."""
    row = DtKtRow.objects.create(section=Section.IMPORT, name="Казалпак", company=imported["receipt"].supplier,
                                 opening_month=OCTOBER)  # fmt: skip
    DtKtRow.objects.filter(pk=row.pk).update(company_code=None)
    line = next(line for line in dtkt.build(OCTOBER).lines if line.row == row)
    assert line.warehouse_from_system and line.credit[EntryKind.WAREHOUSE] == D("32228.42")  # the invoice, USD
    assert [document.credit for document in dtkt.documents_of(dtkt.row_key(row), OCTOBER)] == [D("32228.42")]


def test_import_transport_and_certificates_come_from_the_money_paid_in_the_month(imported):
    """As the sheet's «Транс имп» = «Им-Транс» and «Дек/сер/и дурги услуги» = «Сертификат»: paid from the cash desk
    on «Оборот» line 68, it is the month's import transport, over the month's import receipts — nothing typed."""
    from finance_saber.cashbook.models import Account, Article, CashDesk, Category, Kind, Operation
    from finance_saber.production import import_sheet
    from finance_saber.reporting.models import ReportLine

    line = ReportLine.objects.get(code=68)
    assert LandedRule.objects.filter(kind=LandedCost.Kind.TRANSPORT_IMPORT, line=line, is_active=True).exists()
    category = Category.objects.create(article=Article.objects.create(name="Импорт", kind="expense"),
                                       name="Транспорт импорт", report_line=line)  # fmt: skip
    Operation.objects.create(desk=CashDesk.objects.get(slug="bon"), category=category, kind=Kind.EXPENSE,
                             account=Account.CASH_USD, date=datetime.date(2026, 10, 6),
                             amount=D(1000))  # fmt: skip
    receipt = imported["receipt"]
    lime = receipt.lines.order_by("pk").first()
    (cost,) = landed.rule_costs([OCTOBER])
    assert cost.kind == LandedCost.Kind.TRANSPORT_IMPORT and cost.amount == D(1000) and cost.receipts == [receipt]
    assert landed.allocate().usd[lime.pk][LandedCost.Kind.TRANSPORT_IMPORT] == D("520.00")
    assert landed.rule_costs([datetime.date(2026, 11, 1)]) == []  # no import receipts that month
    report = landed.report(OCTOBER)
    assert report.kinds == [LandedCost.Kind.TRANSPORT_IMPORT]
    assert report.costs[0].url.endswith(f"row=line%3A{line.pk}")
    LandedCost.objects.all().delete()
    MaterialReceipt.objects.all().delete()
    Material.objects.filter(name__startswith="Банка").update(report_code="")
    Material.objects.create(name="Банка Лайм 2", unit="шт", report_code="БанкаЛайм")
    Material.objects.create(name="Банка Анор 2", unit="шт", report_code="БанкаАнор")
    loaded = import_sheet.load(import_workbook(), OCTOBER)
    assert LandedCost.Kind.TRANSPORT_IMPORT in loaded.from_turnover  # the sheet's row 1 isn't loaded again
    assert not LandedCost.objects.filter(kind=LandedCost.Kind.TRANSPORT_IMPORT).exists()


def test_a_kind_counted_from_turnover_cant_be_typed(client, technologist, imported):
    """Import transport and certificates come from «Оборот»: the form doesn't offer them, and refuses them."""
    client.force_login(technologist)
    add = reverse("production:landed_cost_add")
    page = client.get(add)
    kinds = {value for value, _label in page.context["rows"].forms[0].fields["kind"].choices}
    assert LandedCost.Kind.TRANSPORT_IMPORT not in kinds and LandedCost.Kind.BROKER not in kinds
    assert LandedCost.Kind.DUTY in kinds
    refused = client.post(add, {
        "head-date": "2026-10-09", "head-rate": "", "head-gtd_number": "", "head-gtd_date": "",
        "head-receipts": [imported["receipt"].pk], "rows-TOTAL_FORMS": "1", "rows-INITIAL_FORMS": "0",
        "rows-MIN_NUM_FORMS": "0", "rows-MAX_NUM_FORMS": "30", "rows-0-kind": "transport_in", "rows-0-amount": "100",
        "rows-0-currency": "USD", "rows-0-basis": "value",
    })  # fmt: skip
    assert refused.status_code == 200 and not LandedCost.objects.exists()
    assert refused.context["rows"].forms[0].errors["kind"]


def test_the_gtd_credit_the_customs_row_and_its_vat_is_offset(imported):
    """As «УГТК+СТК» in the workbook: the ГТД fee (and duty) its warehouse credit, the import VAT its VAT offset —
    which the «НДС» row then takes as VAT to offset."""
    customs = DtKtRow.objects.create(section=Section.OTHER, name="УГТК+СТК", collects_customs=True,
                                     opening_month=OCTOBER)  # fmt: skip
    vat_row = DtKtRow.objects.create(section=Section.OTHER, name="НДС", collects_vat=True, opening_month=OCTOBER)
    cost(imported["receipt"], LandedCost.Kind.CUSTOMS_FEE, "660000", currency="UZS")
    cost(imported["receipt"], LandedCost.Kind.IMPORT_VAT, "1200000", currency="UZS")
    cost(imported["receipt"], LandedCost.Kind.TRANSPORT_IMPORT, "500")  # no firm, not customs: nobody's row
    lines = {line.row: line for line in dtkt.build(OCTOBER).lines}
    assert lines[customs].credit[EntryKind.WAREHOUSE] == D(55) and lines[customs].credit[EntryKind.VAT] == D(100)
    assert lines[customs].closing == D(-155) and lines[vat_row].vat_from_rows == (D(100), D(0))
    DtKtEntry.objects.create(row=customs, month=OCTOBER, kind=EntryKind.VAT, credit=D(90))  # typed: it wins
    assert next(line for line in dtkt.build(OCTOBER).lines if line.row == customs).credit[EntryKind.VAT] == D(90)


def test_the_customs_fee_of_the_report_is_the_customs_rows_warehouse(imported):
    """Several ГТД in UZS: «Себестоимость импорта» and «УГТК+СТК» in «Дт-Кт» add them up to the same USD."""
    customs = DtKtRow.objects.create(section=Section.OTHER, name="УГТК+СТК", collects_customs=True,
                                     opening_month=OCTOBER)  # fmt: skip
    for amount in ("660000", "1100000", "660000", "1100000", "660000", "660000"):
        item = cost(imported["receipt"], LandedCost.Kind.CUSTOMS_FEE, amount, currency="UZS")
        item.rate = D(12030)
        item.save()
    report = landed.report(OCTOBER)
    line = next(line for line in dtkt.build(OCTOBER).lines if line.row == customs)
    assert report.total(LandedCost.Kind.CUSTOMS_FEE) == line.credit[EntryKind.WAREHOUSE]
    assert line.credit[EntryKind.WAREHOUSE].quantize(D("0.01")) == D("402.33")  # 4 840 000 / 12 030
