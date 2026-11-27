"""Report lines, linking cash-book categories to them, and the expenses report in USD."""

import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from finance_saber.cashbook.models import Account, Article, CashDesk, Category, Company, ExchangeRate, Kind, Operation
from finance_saber.purchases.models import Bill
from finance_saber.reporting import expenses, lines
from finance_saber.reporting.models import Accrual, ReportLine, Section

D = Decimal
OCT = {n: datetime.date(2026, 10, n) for n in range(1, 32)}


def line(name):
    return ReportLine.objects.get(name=name)


def article(name, kind):
    return Article.objects.get_or_create(name=name, defaults={"kind": kind})[0]


def category(of, name):
    return Category.objects.get_or_create(article=of, name=name)[0]


@pytest.fixture
def book(db):
    """Food (cash, UZS), bank fees (bank), customers' money (a balance line), and an unlinked category."""
    ExchangeRate.objects.create(date=OCT[1], rate=D(12000))
    ExchangeRate.objects.create(date=OCT[15], rate=D(12500))
    # Test-only categories (the handbook's own ones may already be linked or used).
    food = category(article("Т Питание", "expense"), "Питание")
    fees = category(article("Т Банк", "expense"), "Комиссия")
    sales = category(article("Т Продажа", "income"), "Продажа")
    odd = category(article("Т Прочее", "expense"), "Требует проверки")
    for each, name in ((food, "Питание"), (fees, "Банковские расходы"), (sales, "Поступления от покупателей")):
        each.report_line = line(name)
        each.save()
    return {"food": food, "fees": fees, "sales": sales, "odd": odd,
            "cash": CashDesk.objects.get(slug="bon"), "bank": CashDesk.objects.get(slug="bank")}  # fmt: skip


def op(book, desk, category, kind, amount, date, account=Account.CASH_UZS, rate=None):
    return Operation.objects.create(
        desk=book[desk], category=book[category], kind=kind, amount=D(amount), date=date, account=account, rate=rate
    )


def test_the_lines_start_from_the_excel_codes(db):
    assert ReportLine.objects.count() == len(lines.LINES)
    assert line("Питание").code == 7 and line("Питание").section == Section.ADMIN
    assert line("Сдано учредителям (дивиденд)").code == 80 and not line("Сдано учредителям (дивиденд)").is_pnl


def test_expenses_in_usd_by_column(book):
    op(book, "cash", "food", Kind.EXPENSE, "120000", OCT[2])  # 10 USD at 12 000
    op(book, "cash", "food", Kind.EXPENSE, "125000", OCT[20])  # 10 USD at 12 500
    op(book, "cash", "food", Kind.INCOME, "60000", OCT[3])  # 5 USD back: counts against
    op(book, "cash", "food", Kind.EXPENSE, "7", OCT[4], account=Account.CASH_USD)  # USD as it is
    op(book, "bank", "fees", Kind.EXPENSE, "26000", OCT[5], account=Account.BANK, rate=D(13000))  # its own rate: 2
    report = expenses.build(OCT[1], OCT[31])
    admin = next(block for block in report.expenses if block.section == Section.ADMIN)
    rows = {row.label: row for row in admin.rows}
    assert rows["Питание"].cells["cash"].usd == D(22)
    assert rows["Банковские расходы"].cells["bank"].usd == D(2)
    assert admin.total == D(24) == report.expense_sum


def test_balance_lines_and_unlinked_are_apart(book):
    op(book, "bank", "sales", Kind.INCOME, "1200000", OCT[2], account=Account.BANK)  # 100 USD from customers
    op(book, "cash", "odd", Kind.EXPENSE, "24000", OCT[2])
    report = expenses.build(OCT[1], OCT[31])
    assert report.expense_sum == 0
    customers = next(row for block in report.balance for row in block.rows if row.label == "Поступления от покупателей")
    assert (customers.inflow, customers.outflow) == (D(100), 0)
    [unlinked] = report.unlinked
    assert (unlinked.label, unlinked.total) == ("Т Прочее › Требует проверки", D(2))


def test_supplier_bills_go_to_the_other_column(book):
    supplier = Company.objects.create(name="Логистика", inn="1")
    Bill.objects.create(supplier=supplier, date=OCT[10], number="1", description="Доставка", amount=D(600000),
                        report_line=line("Транспортные услуги по доставке"))  # fmt: skip
    report = expenses.build(OCT[1], OCT[31])
    selling = next(block for block in report.expenses if block.section == Section.SELLING)
    assert selling.totals["other"] == D(50)


def test_a_day_without_a_rate_is_left_out_and_said(book):
    ExchangeRate.objects.all().delete()
    op(book, "cash", "food", Kind.EXPENSE, "120000", OCT[2])
    report = expenses.build(OCT[1], OCT[31])
    assert report.no_rate == 1 and report.expense_sum == 0


def test_suggestions_for_categories(db):
    by_name = {item.name: item for item in ReportLine.objects.all()}
    dist = article("Дист расход", "expense")
    assert lines.suggest(Category(article=dist, name="Стоянка"), by_name).name == "Транспортные услуги по доставке"
    assert lines.suggest(Category(article=dist, name="Прочие"), by_name) is None  # the article decides: none
    food = article("Питание", "expense")
    assert lines.suggest(Category(article=food, name="Прочие"), by_name).name == "Питание"
    opening = article("Начальный остаток", "income")
    assert lines.suggest(Category(article=opening, name="Начальный остаток"), by_name) is None


def test_the_linking_page_suggests_and_saves(client, finance, book):
    client.force_login(finance)
    url = reverse("reporting:mapping")
    page = client.get(url, {"month": "2026-10"})
    rows = {row["category"].pk: row for row in page.context["rows"]}
    assert rows[book["food"].pk]["selected"] == line("Питание") and not rows[book["food"].pk]["suggested"]
    data = {"month": "2026-10", f"category_{book['odd'].pk}": line("Прочие операционные расходы").pk}
    assert client.post(url, data).status_code == 302
    book["odd"].refresh_from_db()
    assert book["odd"].report_line == line("Прочие операционные расходы")


def test_the_report_pages_and_who_sees_them(client, finance, technologist, book):
    op(book, "cash", "food", Kind.EXPENSE, "120000", OCT[2])
    client.force_login(finance)
    page = client.get(reverse("reporting:expenses"), {"month": "2026-10"})
    assert page.status_code == 200 and "Отчёт по затратам" in page.content.decode()
    detail = client.get(reverse("reporting:expense_detail"), {"month": "2026-10", "line": line("Питание").pk})
    assert len(detail.context["items"]) == 1 and detail.context["total"] == D(10)
    xlsx = client.get(reverse("reporting:expenses"), {"month": "2026-10", "export": "xlsx"})
    assert xlsx["Content-Type"].startswith("application/vnd.openxmlformats")
    assert client.get(reverse("reporting:lines")).status_code == 200
    client.force_login(technologist)
    assert client.get(reverse("reporting:expenses")).status_code == 403


def test_salaries_count_as_charged_and_payments_settle_them(book):
    """Accrual lines: the month's charge is the expense («Прочие»); paying it isn't a second expense."""
    salary = line("Зарплата")
    assert salary.accrual
    pay = category(article("Т Зарплата", "expense"), "Выдача зарплаты")
    pay.report_line = salary
    pay.save()
    book["pay"] = pay
    Accrual.objects.create(month=OCT[1], line=salary, amount=D(250000000), currency="UZS")  # at 12 500: 20 000
    Accrual.objects.create(month=OCT[1], line=line("НДС"), amount=D(500), currency="USD", rate=None)
    op(book, "cash", "pay", Kind.EXPENSE, "120000000", OCT[5])  # 10 000 USD paid
    report = expenses.build(OCT[1], OCT[31])
    rows = {row.label: row for block in report.expenses for row in block.rows}
    assert rows["Зарплата"].cells["other"].usd == D(20000) and rows["Зарплата"].cells["cash"].usd == 0
    assert rows["НДС"].total == D(500)
    assert [(row.label, row.paid) for row in report.paid_on_accruals] == [("Зарплата", D(10000))]
    items = expenses.detail(OCT[1], OCT[31], salary, "other")
    assert [item["usd"] for item in items] == [D(20000)]


def test_the_accruals_page_saves_updates_and_clears(client, finance, technologist, book):
    salary, vat = line("Зарплата"), line("НДС")
    url = reverse("reporting:accruals")
    client.force_login(finance)
    page = client.get(url, {"month": "2026-10"})
    assert page.status_code == 200 and salary in [row["line"] for row in page.context["rows"]]
    client.post(url, {"month": "2026-10", f"amount_{salary.pk}": "828\xa0360\xa0000,50", f"currency_{salary.pk}": "UZS",
                      f"amount_{vat.pk}": "40810", f"currency_{vat.pk}": "USD", f"rate_{vat.pk}": "12100"})  # fmt: skip
    saved = {item.line: item for item in Accrual.objects.filter(month=OCT[1])}
    assert saved[salary].amount == D("828360000.50") and saved[vat].currency == "USD" and saved[vat].rate == 12100
    response = client.post(url, {"month": "2026-10", f"amount_{salary.pk}": "", f"amount_{vat.pk}": "abc"}, follow=True)
    assert set(Accrual.objects.filter(month=OCT[1]).values_list("line", flat=True)) == {vat.pk}  # cleared; bad left
    assert "НДС" in response.content.decode()
    client.force_login(technologist)
    assert client.get(url).status_code == 403


def test_a_report_is_worked_out_once_per_page():
    """Inside request_memo the same arguments give the same report; outside it, each call works it out again."""
    from finance_saber.core.memo import memoized, request_memo

    calls = []

    @memoized
    def heavy(month, lines=None):
        calls.append(month)
        return object()

    with request_memo():
        assert heavy(1, lines=[2, 3]) is heavy(1, lines=[2, 3]) and heavy(2) is not heavy(1, lines=[2, 3])
    heavy(1)
    heavy(1)
    assert calls == [1, 2, 1, 1]
