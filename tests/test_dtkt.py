"""«Дт-Кт» (Взаиморасчёты): each firm's debit and credit for a month in USD, as the balance workbook's sheets."""

import datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance_saber.cashbook.models import Account, Article, CashDesk, Category, Company, ExchangeRate, Kind, Operation
from finance_saber.settlements import dtkt, dtkt_import
from finance_saber.settlements.models import DtKtEntry, DtKtRow, EntryKind, Section

D = Decimal
OCTOBER, NOVEMBER = datetime.date(2026, 10, 1), datetime.date(2026, 11, 1)


def balance_workbook() -> BytesIO:
    """The two sheets as the workbook lays them out: headings on row 3, sections opened in column C."""
    book = openpyxl.Workbook()
    group = book.active
    group.title = "Дт-Кт Внутр.Гр."
    group["F1"] = datetime.datetime(2026, 10, 7)
    group["C2"] = "Внутри компании"
    for cell, text in {"E3": "На начало месяца", "G3": "Оборот", "J3": "На конец месяца", "P3": "НАЛ",
                       "S3": "ПЕРЕЧИСЛЕНИЯ", "W3": "СКЛАД (прих/расх)", "Z3": "Услуги", "AC3": "Зачот НДС",
                       "AF3": "Прочие", "C4": "№", "D4": "Наименование"}.items():  # fmt: skip
        group[cell] = text
    # OU7: owed 1 000 to it; paid us 10 000 by bank, was shipped 15 000, billed us 500 of services, 20 exchange.
    group.append([None, None, 1, 'ООО "OU7 DISTR"', 0, 1000, 15000, 10500, 20, 3480, 0, None, None, None, "OU7",
                  0, 0, None, 0, 10000, None, None, 15000, 0, None, 0, 500])  # fmt: skip
    group.append([None, None, 2, "Симба Самарканд", 5000, 0, 0, 0, None, 5000, 0, None, None, None, "Самарканд"])
    # On the sheet it was paid 50 in cash; the cash desks have nothing of it.
    group.append([None, None, 3, "Ghost", 0, 0, 50, 0, None, 50, 0, None, None, None, "Ghost", 50])
    group.append([None, None, None, "ИТОГО", 5000, 1000])
    group["C10"] = "ПРОЧИЕ"
    group["D12"] = "Наименование"
    group.append([])
    group.append([None, None, 1, "НДС", 0, 0, 0, 0, None, 0, 0, None, None, None, "НДС"])

    raw = book.create_sheet("ДтКт-Сырье")
    raw["C2"] = "Дебиторская/кредиторская задолженность по поставщикам сырья ИМПОРТ"
    for cell, text in {"E3": "На начало месяца", "H3": "Оплата за месяц", "I3": "Приход на склад",
                       "K3": "На конец месяца", "O3": "НАЛ", "R3": "ПЕРЕЧИСЛЕНИЯ", "U3": "Карта",
                       "X3": "СКЛАД (прих/расх)", "AA3": "Услуги", "AD3": "Зачот НДС", "AG3": "Прочие",
                       "C4": "№", "D4": "Наименование"}.items():  # fmt: skip
        raw[cell] = text
    raw.append(
        [None, None, 1, "DOHLER GMBH", 100, 0, None, 0, 60, None, 40, 0, None, "Дохлер"] + [None] * 10 + [60]
    )  # fmt: skip  — 60 received into the warehouse (column Y)
    raw["C7"] = "Дебиторская/кредиторская задолженность по поставщикам сырья МЕСТНЫЙ"
    raw.append([])
    raw.append([None, None, 1, "Local Co", 0, 30, None, 0, 0, None, 0, 30, None, "Локал"])
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return buffer


@pytest.fixture
def money(db):
    """OU7 (code 82) paid us 120 300 000 sum by bank in October: 10 000 USD at 12 030."""
    ExchangeRate.objects.create(date=OCTOBER, rate=D(12030))
    ou7 = Company.objects.create(name='ООО "OU7 DISTR"', report_code=D(82))
    category = Category.objects.create(
        article=Article.objects.create(name="Оплата покупателей", kind="income"), name="Оплата покупателей"
    )
    Operation.objects.create(desk=CashDesk.objects.get(slug="bank"), category=category, kind=Kind.INCOME,
                             account=Account.BANK, date=datetime.date(2026, 10, 5), amount=D(120_300_000),
                             partner=ou7)  # fmt: skip
    return ou7


def test_the_workbook_month_loads_and_october_closes_as_on_the_sheets(money):
    result = dtkt_import.load(balance_workbook())
    assert result.saved and result.month == OCTOBER
    rows = {item.sheet_row.name: item for item in result.loaded}
    assert set(rows) == {'ООО "OU7 DISTR"', "Симба Самарканд", "Ghost", "НДС", "DOHLER GMBH", "Local Co"}
    assert rows['ООО "OU7 DISTR"'].matched_by == "money" and rows['ООО "OU7 DISTR"'].row.source == "company:82.0"
    assert [item.sheet_row.name for item in result.differences] == ["Ghost"]  # its cash isn't in the cash desks
    assert {item.row.section for item in result.loaded} == {Section.GROUP, Section.OTHER, Section.IMPORT,
                                                             Section.LOCAL}  # fmt: skip

    report = dtkt.build(OCTOBER)
    lines = {line.row.name: line for line in report.lines}
    ou7 = lines['ООО "OU7 DISTR"']
    assert ou7.opening == D(-1000) and ou7.credit["bank"] == D(10000)  # money from the bank, not the sheet
    assert ou7.debit[EntryKind.WAREHOUSE] == D(15000) and ou7.credit[EntryKind.SERVICES] == D(500)
    assert ou7.fx == D(20) and ou7.closing == D(3480)
    assert lines["DOHLER GMBH"].closing == D(40) and lines["Local Co"].closing == D(-30)
    assert lines["Симба Самарканд"].closing == D(5000)
    assert lines["Ghost"].closing == 0  # no cash in the system: the difference the loading listed
    assert report.receivable == D(3480 + 5000 + 40) and report.payable == D(30)


def test_the_next_month_opens_with_the_closing_and_entries_typed_in_count(money):
    dtkt_import.load(balance_workbook())
    ou7 = DtKtRow.objects.get(name='ООО "OU7 DISTR"')
    DtKtEntry.objects.create(row=ou7, month=NOVEMBER, kind=EntryKind.VAT, debit=D(100))
    november = {line.row.pk: line for line in dtkt.build(NOVEMBER).lines}
    assert november[ou7.pk].opening == D(3480) and november[ou7.pk].closing == D(3580)
    months = dtkt.history(ou7, NOVEMBER)
    assert [month for month, _line in months] == [OCTOBER, NOVEMBER] and months[-1][1].closing == D(3580)


def test_loading_again_changes_nothing_twice(money):
    dtkt_import.load(balance_workbook())
    first = DtKtRow.objects.count(), DtKtEntry.objects.count()
    again = dtkt_import.load(balance_workbook())
    assert again.created == 0 and (DtKtRow.objects.count(), DtKtEntry.objects.count()) == first
    assert dtkt_import.load(balance_workbook(), dry_run=True).saved is False


def test_the_pages(client, finance, money):
    client.force_login(finance)
    page = client.get(reverse("settlements:dtkt"), {"month": "2026-10"})
    assert page.status_code == 200 and "data-turnover" in page.content.decode()
    assert "data-tv-totals" not in page.content.decode()  # the list is opening, month, closing; kinds inside a firm
    upload = SimpleUploadedFile("balance.xlsx", balance_workbook().getvalue())
    loaded = client.post(reverse("settlements:dtkt_import"), {"file": upload, "month": ""})
    assert loaded.status_code == 200 and loaded.context["result"].saved
    ou7 = DtKtRow.objects.get(name='ООО "OU7 DISTR"')
    content = client.get(reverse("settlements:dtkt"), {"month": "2026-10"}).content.decode()
    assert reverse("settlements:dtkt_row", args=[ou7.pk]) in content

    url = reverse("settlements:dtkt_row", args=[ou7.pk])
    detail = client.get(url, {"month": "2026-10"})
    assert detail.status_code == 200 and len(detail.context["operations"]) == 1
    breakdown = {label: (debit, credit) for label, debit, credit, _source, _url in detail.context["breakdown"]}
    assert breakdown["Перечисления"] == (0, D(10000)) and breakdown["Склад"] == (D(15000), 0)
    saved = client.post(f"{url}?month=2026-11", {"month": "2026-11", "warehouse_auto": "on", "vat_debit": "250",
                                                  "fx": "-10"})  # fmt: skip
    assert saved.status_code == 302
    november = next(line for line in dtkt.build(NOVEMBER).lines if line.row == ou7)
    assert november.debit[EntryKind.VAT] == D(250) and november.fx == D(-10) and november.closing == D(3740)
    assert not DtKtEntry.objects.filter(row=ou7, month=NOVEMBER, kind=EntryKind.WAREHOUSE).exists()

    added = client.post(reverse("settlements:dtkt_row_add"), {"section": Section.GROUP, "name": "New Shop",
                        "opening_month": "2026-11", "opening": "-75", "position": "5", "is_active": "on"})  # fmt: skip
    assert added.status_code == 302
    shop = DtKtRow.objects.get(name="New Shop")
    assert shop.opening == D(-75) and shop.opening_month == NOVEMBER
    assert not any(line.row == shop and line.counted for line in dtkt.build(OCTOBER).lines)
    assert next(line for line in dtkt.build(NOVEMBER).lines if line.row == shop).closing == D(-75)
    export = client.get(reverse("settlements:dtkt"), {"month": "2026-10", "export": "xlsx"})
    assert export["Content-Type"].startswith("application/vnd.openxmlformats")


def test_a_name_with_its_legal_form_spelled_out_is_the_same_firm():
    from finance_saber.cashbook.company_codes import normal

    assert normal('"Drinks Development" Mas`Uliyati Cheklangan Jamiyat') == normal("Drinks Development")
    assert normal('"Bts Express" Mas\'uliyati Cheklangan Jamiyat Xorijiy Korxona') == normal("BTS EXPRESS")


def test_the_vat_row_takes_the_other_side_of_every_firms_vat(money):
    dtkt_import.load(balance_workbook())
    vat = DtKtRow.objects.get(name="НДС")
    assert vat.collects_vat  # the «НДС» row of «Прочие»
    ou7, dohler = DtKtRow.objects.get(name='ООО "OU7 DISTR"'), DtKtRow.objects.get(name="DOHLER GMBH")
    DtKtEntry.objects.create(row=ou7, month=NOVEMBER, kind=EntryKind.VAT, credit=D(70))
    DtKtEntry.objects.create(row=dohler, month=NOVEMBER, kind=EntryKind.VAT, credit=D(30), debit=D(5))
    DtKtEntry.objects.create(row=vat, month=NOVEMBER, kind=EntryKind.VAT, debit=D(12))  # VAT on expenses
    line = next(line for line in dtkt.build(NOVEMBER).lines if line.row == vat)
    assert line.vat_from_rows == (D(100), D(5))
    assert line.debit[EntryKind.VAT] == D(112) and line.credit[EntryKind.VAT] == D(5) and line.closing == D(107)
    assert dtkt.history(vat, NOVEMBER)[-1][1].closing == D(107)


def test_loading_keeps_on_the_vat_row_only_what_no_other_row_carries():
    from finance_saber.settlements.dtkt_import import _beyond

    assert _beyond([D("19841.58"), D("40810.17")], (D(0), D("15771.73"))) == [D("4069.85"), D("40810.17")]
    assert _beyond([D(10), D(0)], (D(0), D(25))) == [D(0), D(15)]


def test_shipments_count_over_a_warehouse_figure_loaded_from_the_workbook(money):
    """The workbook nets a customer's returns into its debit: 1 000 shipped less 200 returned is its 800. The system's
    shipments are the warehouse — debit 1 000, credit 200 — and the workbook's 800 stays beside them as a check."""
    from finance_saber.production.models import Product, ProductShipment

    tea = Product.objects.create(name="Т Чай ДтКт", volume=D("0.45"))
    row = DtKtRow.objects.create(section=Section.OTHER, name="OU7", company_code=D(82), opening_month=OCTOBER)
    for day, amount, is_return in ((3, 12_030_000, False), (9, 2_406_000, True)):
        shipment = ProductShipment.objects.create(
            date=datetime.date(2026, 10, day), customer=money, is_return=is_return
        )
        shipment.lines.create(product=tea, quantity=10, amount=D(amount))
    DtKtEntry.objects.create(row=row, month=OCTOBER, kind=EntryKind.WAREHOUSE, debit=D(800), from_workbook=True)
    line = next(line for line in dtkt.build(OCTOBER).lines if line.row == row)
    assert (line.debit[EntryKind.WAREHOUSE], line.credit[EntryKind.WAREHOUSE]) == (D(1000), D(200))
    assert line.warehouse_from_system and line.workbook_warehouse == D(800)
    # Typed by hand, it is still the month's figure.
    DtKtEntry.objects.filter(row=row).update(from_workbook=False)
    line = next(line for line in dtkt.build(OCTOBER).lines if line.row == row)
    assert (line.debit[EntryKind.WAREHOUSE], line.credit[EntryKind.WAREHOUSE]) == (D(800), D(0))


def test_receipts_the_workbook_keeps_in_services_are_not_credited_twice(money):
    """OU7: shipments 1 000 (debit), and sugar bought from it, 300, which the workbook puts in «Услуги» and the system
    has as a material receipt. The documents take the warehouse — debit 1 000, credit 300 — and «Услуги» loses the
    300, so the closing is the workbook's."""
    from finance_saber.production.models import Material, MaterialReceipt, Product, ProductShipment

    tea = Product.objects.create(name="Т Чай ДтКт2", volume=D("0.45"))
    sugar = Material.objects.create(name="Т Сахар ДтКт", unit="кг")
    row = DtKtRow.objects.create(section=Section.OTHER, name="OU7", company_code=D(82), opening_month=OCTOBER)
    shipment = ProductShipment.objects.create(date=datetime.date(2026, 10, 3), customer=money)
    shipment.lines.create(product=tea, quantity=10, amount=D(12_030_000))
    receipt = MaterialReceipt.objects.create(supplier=money, number="С-1", date=datetime.date(2026, 10, 2))
    receipt.lines.create(material=sugar, quantity=D(100), amount=D(3_609_000), vat_rate=0)
    for kind, debit, credit in ((EntryKind.WAREHOUSE, 1000, 0), (EntryKind.SERVICES, 0, 300)):
        DtKtEntry.objects.create(row=row, month=OCTOBER, kind=kind, debit=D(debit), credit=D(credit),
                                 from_workbook=True)  # fmt: skip
    line = next(line for line in dtkt.build(OCTOBER).lines if line.row == row)
    assert (line.debit[EntryKind.WAREHOUSE], line.credit[EntryKind.WAREHOUSE]) == (D(1000), D(300))
    assert line.credit[EntryKind.SERVICES] == 0 and line.workbook_services_moved == D(300)
    assert line.turnover_credit - line.credit["bank"] - line.credit["cash"] == D(300)


def test_a_row_is_charged_to_a_pnl_line_from_its_form(client, finance, money):
    from finance_saber.reporting.models import ReportLine

    row = DtKtRow.objects.create(section=Section.GROUP, name="Т Дистр", opening_month=OCTOBER)
    promo = ReportLine.objects.get(name="Акции, промо, прочие расходы реализации")
    client.force_login(finance)
    form = client.get(reverse("settlements:dtkt_row_edit", args=[row.pk])).context["form"]
    assert promo in form.fields["expense_line"].queryset
    data = {"section": "group", "name": "Т Дистр", "expense_line": promo.pk, "expense_from": "services",
            "position": 0, "is_active": "on"}  # fmt: skip
    client.post(reverse("settlements:dtkt_row_edit", args=[row.pk]), data)
    row.refresh_from_db()
    assert row.expense_line == promo and row.expense_from == DtKtRow.ExpenseFrom.SERVICES
