"""Salaries: the month's payroll workbook is kept whole — staff, salaries by month, the month's payroll, debts,
advances, drivers — and credits the salaries row of «Дт-Кт» (payroll/importer.py)."""

import datetime
from decimal import Decimal as D
from io import BytesIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance_saber.payroll import importer
from finance_saber.payroll.models import Debt, DriverPay, Employee, PayrollLine, PayrollMonth, SalaryRate
from finance_saber.reporting.models import ReportLine
from finance_saber.settlements.models import DtKtEntry, DtKtRow, EntryKind, Section

OCT = datetime.date(2026, 10, 1)


def workbook() -> bytes:
    book = openpyxl.Workbook()
    month = book.active
    month.title = "10-2026"
    month.append([12000])
    month.append([None, None, None, None, None, None, "Доп. час.", "Всего дней", "Оклад"])
    month.append(["№", None, "Теретория", "Код", "Участок", "должность"])
    #             A  B                     C       D     E               F            G  H   I         J  K  L  M
    month.append([1, "Baratov Behzod", "офис", None, "Производство", "Директор", 2, 27, 17160000, 1, 1, 50000, 100,
                  17160100, "есть", 5000000, None, None, None, 1000000, None, 200000, 10960100, 0, 0])  # fmt: skip
    month.append([2, "Isayeva  Muhabbat", "офис", None, "АУП", "Оператор", 0, 27, 4000000, 1, 1, 0, 0, 4000000, "нет",
                  None, None, None, None, None, None, None, 4000000, 0, 0])  # fmt: skip
    staff = book.create_sheet("формирование оклада")
    staff.append(["BON & Distr"])
    staff.append(["№", "Ф.И.О", "Код", "принят на работу", "Фирма", None, "Специальность", None, "Сектор", "Территория",
                  "Мин", "Макс", "Сентябрь", "Октябрь"])  # fmt: skip
    staff.append([])
    staff.append([None, None, None, None, None, None, "Участок", "должность"])
    row = [1, "Baratov Behzod", "B1", datetime.datetime(2019, 8, 1), "BON", "Офис", "Производство", "Директор", None,
           "офис", 0, 0, 16000000, 17160000] + [None] * 14 + ["Работает", "Октябрь"]  # fmt: skip
    staff.append(row)
    row = [2, "ISAYEVA MUHABBAT", None, None, "BON", "Офис", "АУП", "Оператор", None, "офис", 0, 0, None, 4000000]
    staff.append(row + [None] * 14 + ["Уволен", "Октябрь"])
    staff.append([3, "Old Person", None, None, "DISTR", "таш", "Сбыт", "агент", None, "Кам", 0, 0, 3000000, None]
                 + [None] * 14 + ["Уволен", "Сентябрь"])  # fmt: skip
    for _row in range(4):
        staff.append([])
    block = [None] * 29
    staff.append(block + ["Октябрь", None, "Офис", "Кол-в Рабочих", "DISTR", "Офис", "СКЛАД ГРУППА",
                          "Бон тарговля группа", "Доставка  группа", "Регион", "Кол-в Рабочих", "BON"])  # fmt: skip
    staff.append(block + ["Октябрь", "ИТОГО", 100, 2, 100, 155_760_000, 20_700_000, 628_300_000, 23_600_000,
                          441_174_587, 62, 0])  # fmt: skip
    staff.append(block + ["Октябрь", "В долларах (курс Z1)", 0.01, None, 0.01, 12980, 1725, 52358.333333, 1966.666667,
                          36764.55, None, 0])  # fmt: skip
    debts = book.create_sheet("Долг")
    debts.append([None, None, "Остаток на начало", "Дебит", "Кредит", "Сентябрь", "Октябрь", "На конец"])
    debts.append([1, "Baratov Behzod", 3000000, 1000000, None, 1000000, 500000, 1500000])
    advances = book.create_sheet("аванс")
    advances.append([None, "ФИО"])
    advances.append([1, "Isayeva Muhabbat", None, 1000000])
    drivers = book.create_sheet("Водитель")
    drivers.append([None, "№", "Регион", "IBROXIMOV XAMIDJON", "Итого"])
    drivers.append([None, None, None, 428077404.8, 428077404.8])
    drivers.append([None, None, "%", 4280774.05, 4280774.05])
    drivers.append([None, None, None, 4000000, 4000000])
    drivers.append([None, None, None, 11800000, 11800000])
    data = BytesIO()
    book.save(data)
    return data.getvalue()


@pytest.fixture
def salaries(db):
    return DtKtRow.objects.create(section=Section.OTHER, name="Т Ойлик", opening_month=OCT,
                                  expense_line=ReportLine.objects.get(name="Зарплата"))  # fmt: skip


def test_every_sheet_is_read(salaries):
    book = importer.read(BytesIO(workbook()), "10-2026.xlsx")
    assert book.month == OCT and book.total == D("69030.00") and book.rate == D(12000)
    assert len(book.staff) == 3 and book.working == 1
    baratov = book.staff[0]
    assert (baratov.position, baratov.firm, baratov.group) == ("Директор", "BON", "Офис")
    assert baratov.hired_on == datetime.date(2019, 8, 1)
    assert baratov.rates == {datetime.date(2026, 9, 1): D("16000000.00"), OCT: D("17160000.00")}
    assert len(book.lines) == 2 and book.lines[0]["fines"] == D("200000.00") and book.lines[0]["has_card"]
    assert book.debts[0]["repayments"] == {"2026-09": "1000000.00", "2026-10": "500000.00"}
    assert book.advances[0]["amount"] == D("1000000.00") and book.drivers[0]["total"] == D("11800000.00")


def test_loading_keeps_it_all_and_credits_the_row(client, finance, salaries):
    url = reverse("payroll:upload")
    client.force_login(finance)
    page = client.post(url, {"file": SimpleUploadedFile("10-2026.xlsx", workbook()), "dry_run": "on"})
    assert page.status_code == 200 and page.context["result"].total == D("69030.00")
    assert not PayrollMonth.objects.exists() and not Employee.objects.exists()
    assert client.post(url, {"file": SimpleUploadedFile("10-2026.xlsx", workbook())}).status_code == 302
    payroll = PayrollMonth.objects.get(month=OCT)
    assert payroll.credited == D("69030.00") and payroll.dtkt_row == salaries
    assert Employee.objects.count() == 3  # «Isayeva  Muhabbat» and «ISAYEVA MUHABBAT» are one person
    isayeva = Employee.objects.get(key="isayeva muhabbat")
    assert isayeva.status == Employee.Status.DISMISSED and PayrollLine.objects.filter(employee=isayeva).exists()
    assert SalaryRate.objects.filter(employee__name="Baratov Behzod").count() == 2
    assert Debt.objects.get().employee.name == "Baratov Behzod" and DriverPay.objects.count() == 1
    entry = DtKtEntry.objects.get(row=salaries, month=OCT, kind=EntryKind.SERVICES)
    assert entry.credit == D("69030.00") and "Офис 12 980,00" in entry.note
    # loading the month again replaces it, it doesn't add
    client.post(url, {"file": SimpleUploadedFile("10-2026.xlsx", workbook())})
    assert PayrollLine.objects.count() == 2 and Employee.objects.count() == 3
    for name, args in (("payroll:month", None), ("payroll:employees", None), ("payroll:departments", None),
                       ("payroll:debts", None), ("payroll:employee", [isayeva.pk])):  # fmt: skip
        assert client.get(reverse(name, args=args)).status_code == 200, name
    row_page = client.get(reverse("settlements:dtkt_row", args=[salaries.pk]), {"month": "2026-10"}).content.decode()
    assert "10-2026.xlsx" in row_page and f'href="{reverse("payroll:month")}?month=2026-10"' in row_page  # the source


def test_a_closed_month_is_refused(client, finance, salaries):
    from finance_saber.production.models import ClosedPeriod

    ClosedPeriod.objects.create(closed_until=datetime.date(2026, 10, 31))
    client.force_login(finance)
    client.post(reverse("payroll:upload"), {"file": SimpleUploadedFile("10-2026.xlsx", workbook())})
    assert not DtKtEntry.objects.exists() and not PayrollMonth.objects.exists() and not Employee.objects.exists()


def test_who_sees_salaries(client, operator, salaries):
    client.force_login(operator)
    assert client.get(reverse("payroll:month")).status_code == 403
    assert client.get(reverse("payroll:upload")).status_code == 403


def test_the_debt_ledger(client, finance, salaries):
    """«Долг» opens a borrower's ledger once (what they owed when the month began), the payroll's deduction repays
    from the salary; a loan and a cash repayment are entered on the page, a typed one deleted, a payroll one not."""
    from finance_saber.payroll import debts
    from finance_saber.payroll.models import DebtEntry

    client.force_login(finance)
    client.post(reverse("payroll:upload"), {"file": SimpleUploadedFile("10-2026.xlsx", workbook())})
    baratov = Employee.objects.get(name="Baratov Behzod")
    rows = {row.employee: row for row in debts.month_view(OCT)}
    # 3 000 000 − «Дебит» 1 000 000 − September's 1 000 000 = 1 000 000 owed on 1 October; October repays 500 000
    assert (rows[baratov].opening, rows[baratov].from_salary, rows[baratov].closing) == (D(1000000), D(500000),
                                                                                         D(500000))  # fmt: skip
    isayeva = Employee.objects.get(key="isayeva muhabbat")
    url = reverse("payroll:debts") + "?month=2026-10"
    client.post(url, {"kind": "loan", "employee": isayeva.pk, "date": "2026-10-05", "amount": "2 000 000"})
    client.post(url, {"kind": "repayment", "employee": isayeva.pk, "date": "2026-10-20", "amount": "500000",
                      "method": "cash"})  # fmt: skip
    assert debts.balance_of(isayeva) == D(1500000)
    page = client.get(url)
    assert page.status_code == 200 and {row.employee for row in page.context["rows"]} == {baratov, isayeva}
    typed = DebtEntry.objects.get(employee=isayeva, kind="repayment")
    client.post(url, {"action": "delete", "entry": typed.pk})
    assert debts.balance_of(isayeva) == D(2000000)
    from_payroll = DebtEntry.objects.filter(employee=baratov, payroll__isnull=False).first()
    assert client.post(url, {"action": "delete", "entry": from_payroll.pk}).status_code == 404
    # loading the month again: the payroll's entries are replaced, the typed loan stays
    client.post(reverse("payroll:upload"), {"file": SimpleUploadedFile("10-2026.xlsx", workbook())})
    assert debts.balance_of(baratov) == D(500000) and debts.balance_of(isayeva) == D(2000000)
    card = client.get(reverse("payroll:employee", args=[isayeva.pk]))
    assert card.context["debt_now"] == D(2000000) and 'id="debt-loan"' in card.content.decode()


def test_a_debt_in_a_closed_month_is_refused(client, finance, salaries):
    from finance_saber.payroll.models import DebtEntry
    from finance_saber.production.models import ClosedPeriod

    person = Employee.objects.create(key="t", name="Т Человек")
    ClosedPeriod.objects.create(closed_until=datetime.date(2026, 10, 31))
    client.force_login(finance)
    client.post(reverse("payroll:debts"), {"kind": "loan", "employee": person.pk, "date": "2026-10-05", "amount": "1"})
    assert not DebtEntry.objects.exists()


def test_a_month_not_loaded_says_so(client, finance, salaries):
    client.force_login(finance)
    page = client.get(reverse("payroll:month"), {"month": "2026-11"})
    assert page.context["payroll"] is None and page.context["shown"] == datetime.date(2026, 11, 1)
    assert page.context["previous_month"] == OCT
