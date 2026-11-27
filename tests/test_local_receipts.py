"""Local material receipts from the journal kept from 1C («БАЛАНС» › «Местный»), and how «Дт-Кт» counts them:
without VAT as the supplier's warehouse credit, the VAT as the VAT offset, in USD at the invoice's rate."""

import datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance_saber.cashbook.models import Company, ExchangeRate
from finance_saber.production import local_receipts
from finance_saber.production.models import Material, MaterialMove, MaterialReceipt
from finance_saber.settlements import dtkt, dtkt_import
from finance_saber.settlements.models import DtKtEntry, DtKtRow, EntryKind, Section

D = Decimal
OCTOBER = datetime.date(2026, 10, 1)
HEADINGS = [None, "Код", "№", "Месяц", "Дата", "№ С/Ф", "Поставщик", "Наименование ", "Кол-во",
            "Цена без НДС", "Сумма", "НДС", "Сумма НДС", "Цена с НДС", "Сумма с НДС", None, "Курс", None,
            "Цена без НДС", "Сумма"]  # fmt: skip


def journal(*rows) -> BytesIO:
    """The «Местный» sheet: a summary above, the journal's headings, then one row per invoice line."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Местный"
    sheet.append([10, None, 0])
    sheet.append([0, "Код", "Наименование", "Приход", "Цена", "Сумма UZS"])  # the summary's own headings
    sheet.append([])
    sheet.append(HEADINGS)
    for date, number, supplier, code, quantity, net, rate in rows:
        vat = net * D("0.12")
        sheet.append([None, code, None, date.month, datetime.datetime.combine(date, datetime.time()), number,
                      supplier, code, quantity, net / quantity, net, None, vat, None, net + vat, None, rate,
                      None, 0, net / rate])  # fmt: skip
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return buffer


@pytest.fixture
def setup(db):
    ExchangeRate.objects.create(date=datetime.date(2026, 10, 31), rate=D(12030))
    box = Company.objects.create(name='"MASTERBOX PRINT" MCHJ', report_code=D(130))
    gofra = Material.objects.create(name="Гофра поддон 450", unit="шт", kind=Material.Kind.PACKAGING,
                                    report_code="Гофра450")  # fmt: skip
    sugar = Material.objects.create(name="Сахар белый", unit="кг", report_code="Сахар")
    return {"box": box, "gofra": gofra, "sugar": sugar}


def october_journal():
    return journal(
        (datetime.date(2026, 10, 8), "167", "MASTERBOX PRINT MCHJ", "Гофра450", 3000, D("3214290"), D(11810)),
        (datetime.date(2026, 10, 8), "167", "MASTERBOX PRINT MCHJ", "Сахар", 100, D("1000000"), D(11810)),
        (datetime.date(2026, 10, 9), "170", "MASTERBOX PRINT MCHJ", "Азот", 10, D("50000"), D(11850)),  # unknown
        (datetime.date(2026, 10, 9), "171", "Nobody MCHJ", "Сахар", 10, D("50000"), D(11850)),  # unknown supplier
        (datetime.date(2026, 9, 30), "150", "MASTERBOX PRINT MCHJ", "Сахар", 5, D("10000"), D(11800)),  # September
    )


def test_the_month_loads_as_receipts_with_their_vat_and_rate(setup):
    result = local_receipts.load(october_journal(), month=OCTOBER)
    assert result.saved and result.skipped == 1
    assert list(result.unknown_suppliers) == ["Nobody MCHJ"] and ("Азот", "Азот") in result.unknown_materials
    receipt = MaterialReceipt.objects.get()
    assert (receipt.supplier, receipt.number, receipt.date) == (setup["box"], "167", datetime.date(2026, 10, 8))
    assert {line.vat_rate for line in receipt.lines.all()} == {D(12)} and receipt.usd_rate == D(11810)
    amounts = {line.material: line.amount for line in receipt.lines.all()}
    assert amounts == {setup["gofra"]: D("3600004.80"), setup["sugar"]: D("1120000.00")}  # with VAT
    assert receipt.vat_total == D("505714.80")
    assert MaterialMove.objects.filter(kind=MaterialMove.Kind.RECEIPT).count() == 2

    again = local_receipts.load(october_journal(), month=OCTOBER)
    assert not again.created and len(again.existing) == 1 and MaterialReceipt.objects.count() == 1
    assert local_receipts.load(october_journal(), dry_run=True).saved is False


def test_history_before_the_opening_count_prices_but_isnt_stock_again(setup):
    MaterialMove.objects.create(material=setup["sugar"], date=datetime.date(2026, 10, 22),
                                kind=MaterialMove.Kind.OPENING, quantity=D(500))  # fmt: skip
    local_receipts.load(october_journal(), month=OCTOBER)
    received = set(MaterialMove.objects.filter(kind=MaterialMove.Kind.RECEIPT).values_list("material", flat=True))
    assert received == {setup["gofra"].pk}  # the sugar of the 8th is in the count of the 22nd


def test_dtkt_counts_a_receipt_without_vat_as_warehouse_and_its_vat_as_the_offset(setup):
    local_receipts.load(october_journal(), month=OCTOBER)
    row = DtKtRow.objects.create(section=Section.LOCAL, name="MASTERBOX PRINT MCHJ", company_code=D(130),
                                 opening_month=OCTOBER)  # fmt: skip
    line = next(line for line in dtkt.build(OCTOBER).lines if line.row == row)
    net = (D("3214290") + D("1000000")) / D(11810)
    assert line.warehouse_from_system
    assert line.credit[EntryKind.WAREHOUSE].quantize(D("0.01")) == net.quantize(D("0.01")) == D("356.84")
    assert line.credit[EntryKind.VAT].quantize(D("0.01")) == (net * D("0.12")).quantize(D("0.01")) == D("42.82")
    documents = dtkt.documents_of(D(130), OCTOBER)
    assert len(documents) == 1 and documents[0].rate == D(11810) and documents[0].vat.quantize(D("0.01")) == D("42.82")


def test_loading_the_balance_workbook_leaves_the_warehouse_to_the_receipts_when_they_agree(setup):
    local_receipts.load(october_journal(), month=OCTOBER)
    net = ((D("3214290") + D("1000000")) / D(11810)).quantize(D("0.01"))
    vat = (net * D("0.12")).quantize(D("0.01"))
    book = openpyxl.Workbook()
    raw = book.active
    raw.title = "ДтКт-Сырье"
    for cell, text in {"E3": "На начало месяца", "H3": "Оплата за месяц", "I3": "Приход на склад",
                       "K3": "На конец месяца", "O3": "НАЛ", "R3": "ПЕРЕЧИСЛЕНИЯ", "U3": "Карта",
                       "X3": "СКЛАД (прих/расх)", "AA3": "Услуги", "AD3": "Зачот НДС", "AG3": "Прочие",
                       "C4": "№", "D4": "Наименование"}.items():  # fmt: skip
        raw[cell] = text
    raw["C5"] = "Дебиторская/кредиторская задолженность по поставщикам сырья МЕСТНЫЙ"
    closing = -(net + vat)
    # The sheet put the receipts' VAT under «Услуги», as it does for some suppliers.
    raw.append([None, None, 1, "MASTERBOX PRINT MCHJ", 0, 0, None, 0, net + vat, None, closing if closing > 0 else 0,
                -closing, None, "МастерБокс"] + [None] * 10 + [net, None, None, vat])  # fmt: skip
    group = book.create_sheet("Дт-Кт Внутр.Гр.")
    for cell, text in {"E3": "На начало месяца", "G3": "Оборот", "J3": "На конец месяца", "C4": "№",
                       "D4": "Наименование"}.items():  # fmt: skip
        group[cell] = text
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)

    result = dtkt_import.load(buffer, month=OCTOBER)
    item = next(item for item in result.loaded if item.sheet_row.name == "MASTERBOX PRINT MCHJ")
    assert item.row.source == "company:130.0" and item.warehouse_from_system
    kinds = set(DtKtEntry.objects.filter(row=item.row, month=OCTOBER).values_list("kind", flat=True))
    assert EntryKind.WAREHOUSE not in kinds and EntryKind.SERVICES not in kinds  # both are the receipts'
    line = next(line for line in dtkt.build(OCTOBER).lines if line.row == item.row)
    assert abs(line.closing - closing) < D("0.02") and line.credit[EntryKind.SERVICES] == 0


def test_the_upload_page(client, technologist, setup):
    client.force_login(technologist)
    url = reverse("production:receipts_import")
    assert client.get(url).status_code == 200
    upload = SimpleUploadedFile("balance.xlsx", october_journal().getvalue())
    page = client.post(url, {"file": upload, "month": "2026-10"})
    assert page.status_code == 200 and page.context["result"].saved and MaterialReceipt.objects.count() == 1
    assert reverse("production:receipts_import") in client.get(reverse("production:receipts")).content.decode()
    receipt = MaterialReceipt.objects.get()
    detail = client.get(reverse("production:receipt", args=[receipt.pk])).content.decode()
    assert "USD" in detail and "810" in detail and "12%" in detail
