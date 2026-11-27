"""Company codes from «Фин оборот»: by INN (sheet «Code»), else by name (sheet «оборот»)."""

import datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance_saber.cashbook import company_codes
from finance_saber.cashbook.models import Account, Article, CashDesk, Category, Company, ExchangeRate, Kind, Operation
from finance_saber.reporting import expenses
from finance_saber.reporting.models import ReportLine

D = Decimal


def workbook():
    """«Code»: bank strings (account/INN/name) and codes; «оборот»: the code list, companies from 81."""
    book = openpyxl.Workbook()
    code = book.active
    code.title = "Code"
    code.append([None, None, None, None, "Неименование", "код"])
    code.append([None, None, None, None, '20208000605538853001/309642777/ООО "OU7 DISTR"', 82])
    code.append([None, None, None, None, '16401000400950671001/305900839/OOO "BON NATURAL DRINK"', 110])  # ойлик
    code.append([None, None, None, None, "20208000905589315001/310030550/DAVR SALES MCHJ", 95])
    turnover = book.create_sheet("оборот")
    turnover.append([10, "Наименование", "Код"])
    turnover.append(["РАСХОДЫ ВКЛ С-СТЬ", "Зарплата", 1])
    turnover.append(["Дт-Кт Внутр.Гр.", 'ООО "HAVAS FOOD"', 81])
    turnover.append([None, "TRUST SILVER SALES", 89.1])
    turnover.append([None, "ойлик", 110])
    turnover.append([None, "Корея", 105])
    return book


@pytest.fixture
def companies(db):
    return {
        "ou7": Company.objects.create(name='"OU7 DISTR" MCHJ', inn="309642777"),
        "havas": Company.objects.create(name='"HAVAS FOOD" MCHJ'),
        "trust": Company.objects.create(name="Trust Silver Sales"),
        "davr": Company.objects.create(name="Davr Sales", inn="310030550", report_code=D("95.5")),  # has one already
        "ours": Company.objects.create(name="BON NATURAL DRINK", inn="305900839", is_own=True),
    }


def test_codes_by_inn_then_by_name(companies):
    result = company_codes.load(workbook())
    for company in companies.values():
        company.refresh_from_db()
    assert companies["ou7"].report_code == 82  # by INN
    assert companies["havas"].report_code == 81  # by name, the legal form and quotes aside
    assert companies["trust"].report_code == D("89.1")
    assert companies["davr"].report_code == D("95.5")  # kept
    assert companies["ours"].report_code is None  # our own company: no code (110 is salaries anyway)
    assert (len(result.by_inn), len(result.by_name), len(result.kept)) == (1, 2, 1)
    assert result.not_found == [("Корея", D(105))]  # «ойлик» isn't a company: not even listed


def test_a_filial_shows_its_head_companys_code(companies):
    companies["ou7"].report_code = D(82)
    companies["ou7"].save()
    shop = Company.objects.create(name="OU7 Toshkent 1", parent=companies["ou7"])
    assert shop.fin_code == 82 and Company(name="Без кода").fin_code is None


def test_the_upload_and_the_search_by_code(client, finance, companies):
    client.force_login(finance)
    buffer = BytesIO()
    workbook().save(buffer)
    upload = SimpleUploadedFile("Фин оборот.xlsx", buffer.getvalue())
    response = client.post(reverse("cashbook:company_codes_import"), {"file": upload}, follow=True)
    assert "Коды загружены" in response.content.decode()
    names = [company.name for company in client.get(reverse("cashbook:companies"), {"q": "82"}).context["companies"]]
    assert names == ['"OU7 DISTR" MCHJ']


def test_customer_money_by_company_in_the_expenses_report(companies):
    companies["ou7"].report_code = D(82)
    companies["ou7"].save()
    ExchangeRate.objects.create(date=datetime.date(2026, 10, 1), rate=D(12000))
    article = Article.objects.get_or_create(name="Т Продажа", defaults={"kind": "income"})[0]
    sales = Category.objects.create(article=article, name="Продажа",
                                    report_line=ReportLine.objects.get(name="Поступления от покупателей"))  # fmt: skip
    Operation.objects.create(desk=CashDesk.objects.get(slug="bon"), category=sales, kind=Kind.INCOME,
                             amount=D(1200000), date=datetime.date(2026, 10, 2), account=Account.CASH_UZS,
                             partner=companies["ou7"])  # fmt: skip
    report = expenses.build(datetime.date(2026, 10, 1), datetime.date(2026, 10, 31))
    row = next(row for block in report.balance for row in block.rows if row.label == "Поступления от покупателей")
    assert row.by_company == [(companies["ou7"], D(82), D(100), 0)]
