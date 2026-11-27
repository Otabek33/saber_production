"""Distributor compensations: the «Компенсация» workbook's «Лист1» loaded month by month, the calculation, and the
check against the distributor's «Услуги» in «Дт-Кт» (1C)."""

import datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance_saber.cashbook.models import Company, CompanyAlias, ExchangeRate
from finance_saber.settlements import compensations
from finance_saber.settlements.models import Compensation, DtKtEntry, DtKtRow, EntryKind, Section

D = Decimal
OCTOBER = datetime.date(2026, 10, 1)
HEADINGS = ["Регион", None, "И. Ф. О.", "Кулга олиш", "Продажа", None, "Организация", "Название фирмы",
            "ПРОДАЖА ОБЪЁМ", "%", "ИТОГ ЗРП", "% ОТ ПРОДАЖ", "Компенсация-1 зп", "Компенсация-2 omd",
            "Компенсация-3 акции", "Компенсация-4 брак", "ИТОГ", "НДС", "Сумма с НДС"]  # fmt: skip


def workbook() -> BytesIO:
    """Bukhara: two agents (pay 10 000 000 + 6 000 000, sales 60 000 000 + 40 000 000), 10%; Samarkand: a fixed pay
    typed in, no agents of its own beside the region's first distributor."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Лист1"
    sheet.append(HEADINGS)
    sheet.append(["Bukhara BKH", "BKH CR11", "AGENT ONE", 10_000_000, 60_000_000, None, "Bukhara BKH",
                  '"LETS MAKE BUSINES" MCHJ', 100_000_000, 0.1, 16_000_000, 10_000_000, 6_000_000, 500_000, 250_000,
                  100_000, 6_850_000, 822_000, 7_672_000])  # fmt: skip
    sheet.append(["Bukhara BKH", "BKH CR12", 0, 6_000_000, 40_000_000, None, "Samarkand SMR", "Baraka Woters", None,
                  0.1, 2_000_000, None, None, None, None, None, 2_000_000, 240_000, 2_240_000])  # fmt: skip
    sheet.append([None] * 6 + ["Организация", "% Завод", "% Дистр"])  # the OMD table under it
    sheet.append([None] * 6 + ["Bukhara BKH", 1, 0])
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return buffer


@pytest.fixture
def firms(db):
    ExchangeRate.objects.create(date=datetime.date(2026, 10, 31), rate=D(12000))
    lets = Company.objects.create(name="LET`S MAKE BUSINESS", report_code=D(99))
    CompanyAlias.objects.create(name='"LETS MAKE BUSINES" MCHJ', company=lets)
    return {"lets": lets}


def test_the_month_name_in_the_file():
    assert compensations.month_of("Компенсация_Дистры_Акции_и_ЗП_октябрь_2026_фин_.xlsx") == OCTOBER
    assert compensations.month_of("compensation.xlsx") is None


def test_the_workbook_loads_and_counts_as_the_file(firms):
    result = compensations.load(workbook(), OCTOBER)
    assert result.saved and not result.differences
    bukhara = Compensation.objects.get(region="Bukhara BKH")
    assert bukhara.company == firms["lets"] and bukhara.agents.count() == 2 and bukhara.share == D(10)
    assert bukhara.salaries_typed is None and bukhara.sales_typed is None  # the agents' sums
    assert bukhara.salary_part == D(6_000_000) and bukhara.total == D(6_850_000) and bukhara.with_vat == D(7_672_000)
    baraka = Compensation.objects.get(name="Baraka Woters")
    assert baraka.company is None and baraka.salaries_typed == D(2_000_000) and baraka.total == D(2_000_000)
    assert [item.compensation.name for item in result.unmatched] == ["Baraka Woters"]

    compensations.load(workbook(), OCTOBER)  # loading the month again replaces it
    assert Compensation.objects.count() == 2


def test_beside_the_services_in_dtkt(firms):
    compensations.load(workbook(), OCTOBER)
    row = DtKtRow.objects.create(section=Section.GROUP, name="LET'S MAKE BUSINESS", company_code=D(99),
                                 opening_month=OCTOBER)  # fmt: skip
    DtKtEntry.objects.create(row=row, month=OCTOBER, kind=EntryKind.SERVICES, credit=D(600))
    checks, rate = compensations.check(OCTOBER)
    item = next(item for item in checks if item.compensation.region == "Bukhara BKH")
    assert rate == D(12000) and item.row == row and item.services == D(600)
    assert item.usd.quantize(D("0.01")) == D("639.33") and item.difference.quantize(D("0.01")) == D("39.33")


def test_the_pages(client, finance, firms):
    client.force_login(finance)
    url = reverse("settlements:compensations")
    upload = SimpleUploadedFile("Компенсация_октябрь_2026.xlsx", workbook().getvalue())
    loaded = client.post(url, {"file": upload, "month": ""})
    assert loaded.status_code == 302 and Compensation.objects.count() == 2
    page = client.get(url, {"month": "2026-10"})
    assert page.status_code == 200 and len(page.context["checks"]) == 2 and page.context["unmatched"]
    baraka = Compensation.objects.get(name="Baraka Woters")
    baraka_firm = Company.objects.create(name='"BARAKA WATERS GROUP" MCHJ', report_code=D("89.2"))
    detail = reverse("settlements:compensation", args=[baraka.pk])
    assert client.get(detail).status_code == 200
    saved = client.post(detail, {"month": "2026-10", "region": "Samarkand SMR", "company": baraka_firm.pk,
                                 "name": "Baraka Woters", "share": "10", "salaries_typed": "2 500 000",
                                 "sales_typed": "0", "vat_rate": "12", "note": ""})  # fmt: skip
    assert saved.status_code == 302
    baraka.refresh_from_db()
    assert baraka.company == baraka_firm and baraka.total == D(2_500_000)
    assert CompanyAlias.objects.filter(name="Baraka Woters", company=baraka_firm).exists()  # found next month
    assert client.post(reverse("settlements:compensation_delete", args=[baraka.pk])).status_code == 302
    assert Compensation.objects.count() == 1
