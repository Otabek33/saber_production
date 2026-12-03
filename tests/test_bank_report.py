"""The bank's statement of all our accounts (ABS/Клиент-Банк, an HTML table named .xls)."""

import datetime
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance_saber.cashbook import bank_report
from finance_saber.cashbook.models import Account, Article, CashDesk, Category, ExchangeRate, Kind, Operation

D = Decimal
MAIN, BLOCK, USD, SALARY = (
    "20208000700950671001",
    "22613000700950671222",
    "22614840900950671004",
    "23106000900950671001",
)
OURS = "305900839"
CUSTOMER = "20208000605538853001/309642777/ООО «OU7»"
SUPPLIER = "10501840800090066001/000000000/BANK OF NEW YORK MELLON"


def section(number, opening, closing, lines):
    rows = ['<tr><td colspan="2">01095 / ASIA ALLIANCE BANK</td><td>Изг: 24.11.2026</td></tr>',
            '<tr><td>Сведения о работе счета c 01.10.2026 по 31.10.2026</td></tr>',
            f'<tr><td>Cчет: {number} ООО "BON NATURAL DRINK" ИНН : {OURS}</td></tr>',
            f"<tr><td>Остаток на начало периода: {opening}</td>"
            f"<td>Остаток на конец периода: {closing}</td></tr>"]  # fmt: skip
    for when, reference, document, debit, credit, purpose in lines:
        rows.append(f"<tr><td>{when}</td><td>{reference}</td><td>{document}</td><td>1</td><td>01095</td>"
                    f"<td>{debit}</td><td>{credit}</td><td>{purpose}</td></tr>")  # fmt: skip
    rows.append("<tr><td>Итоговый оборот за период:</td><td></td><td></td><td></td></tr>")
    return "".join(rows)


def statement():
    main = section(MAIN, "1 000 000.00", "75 000 000.00", [
        ("02.10.2026 10:00:00", CUSTOMER, "583", "", "200 000 000.00", "Оплата за напитки"),
        ("02.10.2026 11:00:00", f"{BLOCK}/{OURS}/OOO BON", "1", "120 000 000.00", "", "00611 Резервирование конв"),
        ("03.10.2026 12:00:00", f"{SALARY}/{OURS}/ООО BON", "2", "6 000 000.00", "", "Перечисляется заработная плата"),
    ])  # fmt: skip
    block = section(BLOCK, "0.00", "0.00", [
        ("02.10.2026 11:00:00", f"{MAIN}/{OURS}/OOO BON", "1", "", "120 000 000.00", "00611 Резервирование конв"),
        ("02.10.2026 11:30:00", "17101000300001095001/207018693/Позиционный счет", "3", "120 000 000.00", "",
         "POZ сум экв сконв."),
    ])  # fmt: skip
    usd = section(USD, "0.00", "0.00", [
        ("02.10.2026 11:31:00", "17101840700001095001/207018693/Позиционный счет", "4", "", "10 000.00",
         "71011 POZ зачисл сконв. в/с по курсу 12000"),
        ("02.10.2026 15:00:00", SUPPLIER, "5", "10 000.00", "", "PAYMENT ACC. TO THE CONTRACT"),
    ])  # fmt: skip
    salary = section(SALARY, "0.00", "0.00", [
        ("03.10.2026 12:00:00", f"{MAIN}/{OURS}/ООО BON", "2", "", "6 000 000.00", "Перечисляется заработная плата"),
        ("03.10.2026 13:00:00", "22618000000000000001/111111111/Иванов", "6", "6 000 000.00", "", "Зарплата"),
    ])  # fmt: skip
    page = f"<html><head><meta charset='windows-1251'></head><body><table>{main}{block}{usd}{salary}"
    return (page + "</table></body></html>").encode("cp1251")


@pytest.fixture
def desk(db):
    ExchangeRate.objects.create(date=datetime.date(2026, 10, 1), rate=D(12000))
    desk = CashDesk.objects.get(slug="bank")
    Article.objects.get_or_create(name="Взаиморасчеты с персоналом", defaults={"kind": "expense"})
    opening = Category.objects.get_or_create(
        article=Article.objects.get_or_create(name="Т Начальный", defaults={"kind": "income"})[0], name="Начальный"
    )[0]
    Operation.objects.create(desk=desk, category=opening, kind=Kind.INCOME, account=Account.BANK,
                             date=datetime.date(2026, 9, 30), amount=D(1000000))  # fmt: skip
    return desk


def test_every_account_once_and_the_balances_match(desk):
    sections = bank_report.read(statement())
    assert [section.account for section in sections] == [Account.BANK, Account.BANK_BLOCK, Account.BANK_USD, None]
    result = bank_report.record(sections, desk)
    ops = desk.operations.filter(date__month=10)
    reserve = ops.get(kind=Kind.TRANSFER, to_account=Account.BANK_BLOCK)  # one transfer for two sections' lines
    assert reserve.amount == D(120000000)
    conversion = ops.get(kind=Kind.TRANSFER, account=Account.BANK_BLOCK)
    assert (conversion.to_account, conversion.to_amount, conversion.rate) == (Account.BANK_USD, D(10000), D(12000))
    assert ops.get(account=Account.BANK_USD, kind=Kind.EXPENSE).category.name == "Импорт поставщики"
    # The payroll: one payment from the main account; the salary project's card payouts aren't loaded.
    payroll = ops.get(account=Account.BANK, kind=Kind.EXPENSE, amount=D(6000000))
    assert payroll.to_account == "" and not ops.filter(note="Зарплата").exists()
    assert result.skipped_accounts == []  # the salary account is left out on purpose, not reported
    assert all(check.ok for check in result.checks), [(c.account, c.difference) for c in result.checks]
    again = bank_report.record(bank_report.read(statement()), desk)
    assert again.total == 0 and again.converted == 0 and not again.extra


def test_an_earlier_reservation_expense_becomes_the_transfer_and_strays_are_listed(desk):
    imports = Category.objects.get_or_create(
        article=Article.objects.get_or_create(name="Импорт поставщики", defaults={"kind": "expense"})[0],
        name="Импорт поставщики",
    )[0]
    old = Operation.objects.create(desk=desk, category=imports, kind=Kind.EXPENSE, account=Account.BANK,
                                   date=datetime.date(2026, 10, 2), amount=D(120000000), note="Резерв")  # fmt: skip
    stray = Operation.objects.create(desk=desk, category=imports, kind=Kind.EXPENSE, account=Account.BANK,
                                     date=datetime.date(2026, 10, 19), amount=D(777), note="не в выписке")  # fmt: skip
    result = bank_report.record(bank_report.read(statement()), desk)
    old.refresh_from_db()
    assert (old.kind, old.to_account, result.converted) == (Kind.TRANSFER, Account.BANK_BLOCK, 1)
    assert result.extra == [stray]  # listed, not removed
    main = next(check for check in result.checks if check.account == Account.BANK)
    assert main.period_difference == D(-777)


def test_the_upload_on_the_bank_page(client, finance, desk):
    client.force_login(finance)
    upload = SimpleUploadedFile("CBreport21.xls", statement())
    page = client.post(reverse("cashbook:statement_upload", kwargs={"desk": "bank"}), {"file": upload}, follow=True)
    assert page.status_code == 200
    assert desk.operations.filter(kind=Kind.TRANSFER, to_account=Account.BANK_USD).exists()


def test_a_budget_payment_goes_by_its_purpose(desk):
    from finance_saber.cashbook import bank, purpose_rules
    from finance_saber.cashbook.models import Counterparty
    from finance_saber.reporting.models import ReportLine

    budget = Article.objects.get_or_create(name="Гос Бюджет", defaults={"kind": "expense"})[0]
    treasury = Counterparty.objects.create(reference="T/1/Казначейство", name="Казначейство", article=budget)
    vat, _classified = bank.bank_category(desk, treasury, Kind.EXPENSE, "08102~Оплата НДС за сентябрь")
    assert vat.report_line == ReportLine.objects.get(code=55)
    other, _classified = bank.bank_category(desk, treasury, Kind.EXPENSE, "Оплата по разным")
    assert other.name == "Гос Бюджет"  # no tax named: where the counterparty files it
    customer = Counterparty.objects.create(reference="C/2/Клиент", name="Клиент")
    assert purpose_rules.refine(other, "в т.ч. НДС 12%", Kind.INCOME) == other  # money in: never a tax
    assert customer.category is None


def test_a_counterparty_category_wins_over_its_article(desk):
    from finance_saber.cashbook import bank
    from finance_saber.cashbook.models import Counterparty

    article = Article.objects.get_or_create(name="Т Маркетинг", defaults={"kind": "expense"})[0]
    digital = Category.objects.create(article=article, name="Digital marketing")
    agency = Counterparty.objects.create(reference="A/3/Агентство", name="Агентство", article=article, category=digital)
    assert bank.bank_category(desk, agency, Kind.EXPENSE)[0] == digital


def test_the_opening_is_corrected_to_the_statement(client, finance, desk):
    """The books start the period 600 000 short: the button books the difference the day before it."""
    desk.operations.update(amount=D(400000))
    client.force_login(finance)
    upload = SimpleUploadedFile("CBreport21.xls", statement())
    client.post(reverse("cashbook:statement_upload", kwargs={"desk": "bank"}), {"file": upload})
    page = client.get(reverse("cashbook:operations", kwargs={"desk": "bank"}))
    [item] = page.context["corrections"]
    assert (item["account"], item["difference"]) == (Account.BANK, D(600000))
    client.post(reverse("cashbook:correct_opening", kwargs={"desk": "bank"}), {"account": Account.BANK})
    correction = desk.operations.get(source__startswith="correction:")
    assert (correction.kind, correction.date, correction.amount) == (Kind.INCOME, datetime.date(2026, 9, 30), 600000)
    assert correction.category.article.name == "Корректировка остатка (+)"
    assert not correction.category.article.in_cash_flow
    assert not client.get(reverse("cashbook:operations", kwargs={"desk": "bank"})).context["corrections"]


def test_a_closed_day_puts_the_correction_on_the_first_open_one(desk, finance):
    from finance_saber.production.models import ClosedPeriod

    ClosedPeriod.objects.create(closed_until=datetime.date(2026, 9, 30))
    done = bank_report.correct_opening(desk, Account.BANK, datetime.date(2026, 10, 1), D(900000), user=finance)
    assert done.moved and done.operation.date == datetime.date(2026, 10, 1)
    assert (done.operation.kind, done.operation.amount) == (Kind.EXPENSE, D(100000))
    assert bank_report.correct_opening(desk, Account.BANK, datetime.date(2026, 10, 2), D(900000)).operation is None
