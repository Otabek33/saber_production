"""«Фин оборот»: the bank's sub-accounts (block, USD, export, RUB) and the months before «Банк» starts."""

import datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance_saber.cashbook import bank, fin_turnover
from finance_saber.cashbook.ledger import balances
from finance_saber.cashbook.models import (
    Account,
    Article,
    CashDesk,
    Category,
    Company,
    ExchangeRate,
    Kind,
    Operation,
)
from finance_saber.reporting import expenses

D = Decimal
day = datetime.date
UZS_SHEET = ["№", "Дата", "От Кого/Кому", "Примечание", "Код", "Сум-приход", "Сум-расход", "USD-приход", "USD-расход",
             "Курс", "Коефф", "Сум-остаток"]  # fmt: skip
USD_SHEET = ["№", "Дата", "От Кого/Кому", "Примечание", "Код", "USD-приход", "USD-расход", "USD-остаток"]
RUB_SHEET = ["№", "Дата", "От Кого/Кому", "Примечание", "Код", "Рубл-приход", "Рубл-расход", "USD-приход2",
             "USD-расход3", "Курс рубл"]  # fmt: skip
CUSTOMER = '20208000600000000001/301234567/ООО "КЛИЕНТ"'
OURS = '20208000700950671001/305900839/OOO "BON NATURAL DRINK"'
NY = "10501840800090066001/000000000/BANK OF NEW YORK MELLON"


def sheet(book, name, header, rows, opening=None):
    page = book.create_sheet(name)
    page.append([])
    page.append(header)
    if opening is not None:
        page.append([0, None, None, None, 150, None, None, None, None, None, None, opening])
    for values in rows:
        row = [None] * len(header)
        for column, value in values.items():
            row[header.index(column)] = value
        row[0] = 1
        page.append(row)


def at(date):
    return datetime.datetime.combine(date, datetime.time())


def workbook():
    book = openpyxl.Workbook()
    book.remove(book.active)
    reserve = "00611 Резервирование сум ср-в для конв 2 000.00 Доллар США"
    reserve_rub = "00611 Резервирование сум ср-в для конв 100 000.00 Российский рубль"
    sheet(book, "Asia", UZS_SHEET, opening=1_000_000, rows=[
        {"Дата": at(day(2026, 3, 5)), "От Кого/Кому": CUSTOMER, "Примечание": "Оплата за напитки", "Код": 82,
         "Сум-приход": 50_000_000},
        {"Дата": at(day(2026, 3, 10)), "От Кого/Кому": OURS, "Примечание": reserve, "Код": 70,
         "Сум-расход": 24_000_000},
        {"Дата": at(day(2026, 3, 19)), "От Кого/Кому": OURS, "Примечание": reserve_rub, "Код": 70,
         "Сум-расход": 15_000_000},
        {"Дата": at(day(2026, 4, 2)), "От Кого/Кому": OURS, "Примечание": reserve, "Код": 70,
         "Сум-расход": 120_000_000},  # April: «Банк» has it already, not read
    ])  # fmt: skip
    sheet(book, "Азия блок", UZS_SHEET, rows=[
        {"Дата": at(day(2026, 3, 10)), "Примечание": reserve, "Код": 70, "Сум-приход": 24_000_000},
        {"Дата": at(day(2026, 3, 11)), "Примечание": "POZ сум экв сконв.", "Код": 72, "Сум-расход": 24_000_000,
         "USD-расход": 2000},
        {"Дата": at(day(2026, 3, 19)), "Примечание": reserve_rub, "Код": 70, "Сум-приход": 15_000_000},
        {"Дата": at(day(2026, 3, 20)), "Примечание": "POZ сум экв сконв.", "Код": 72, "Сум-расход": 15_000_000,
         "USD-расход": 999},  # the sheet's USD figure is off: paired by UZS
        {"Дата": at(day(2026, 4, 2)), "Примечание": reserve, "Код": 70, "Сум-приход": 120_000_000},
        {"Дата": at(day(2026, 4, 3)), "Примечание": "POZ сум экв сконв.", "Код": 72, "Сум-расход": 120_000_000,
         "USD-расход": 10000},
    ])  # fmt: skip
    sheet(book, "Азия USD", USD_SHEET, rows=[
        {"Дата": at(day(2026, 3, 10)), "Примечание": "POZ зачисл сконв. в/с по курсу 12000", "Код": 72,
         "USD-приход": 2000},  # a day before the block's side
        {"Дата": at(day(2026, 3, 15)), "От Кого/Кому": NY, "Примечание": "PAYMENT", "Код": 59, "USD-расход": 2000},
        {"Дата": at(day(2026, 4, 2)), "Примечание": "POZ зачисл сконв. в/с по курсу 12000", "Код": 72,
         "USD-приход": 10000},
        {"Дата": at(day(2026, 4, 5)), "От Кого/Кому": NY, "Примечание": "PAYMENT", "Код": 105.1,
         "USD-расход": 10000},
    ])  # fmt: skip
    sheet(book, "Азия экспорт", USD_SHEET, rows=[
        {"Дата": at(day(2026, 4, 15)), "Примечание": "Зачисление э/в по контракту", "Код": 142, "USD-приход": 5000},
        {"Дата": at(day(2026, 4, 20)), "Примечание": "PS продажа своб.в/с по курсу 12000", "Код": 71,
         "USD-расход": 5000},
    ])  # fmt: skip
    sheet(book, "RUBL", RUB_SHEET, rows=[
        {"Дата": at(day(2026, 3, 20)), "Примечание": "POZ зачисл сконв.", "Код": 72, "Рубл-приход": 100_000,
         "USD-приход2": 1250, "Курс рубл": 150},
        {"Дата": at(day(2026, 3, 21)), "Примечание": "PREDOPLATA", "Код": 60, "Рубл-расход": 100_000,
         "USD-расход3": 1250, "Курс рубл": 150},
    ])  # fmt: skip
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return buffer


@pytest.fixture
def bank_desk(db):
    """«Банк» from April: its opening balance, a reservation recorded as a payment, export currency sold."""
    for date in (day(2026, 3, 1), day(2026, 4, 1)):
        ExchangeRate.objects.create(date=date, rate=D(12000))
    desk = CashDesk.objects.get(slug="bank")
    opening = Category.objects.get_or_create(
        article=Article.objects.get_or_create(name="Начальный остаток", defaults={"kind": "income"})[0],
        name="Начальный остаток",
    )[0]
    imports = Category.objects.get_or_create(
        article=Article.objects.get_or_create(name="Импорт поставщики", defaults={"kind": "expense"})[0],
        name="Импорт поставщики",
    )[0]
    export = Category.objects.get_or_create(
        article=Article.objects.get_or_create(name="Денежные поступления от экспорта", defaults={"kind": "income"})[0],
        name="Денежные поступления от экспорта",
    )[0]

    def add(category, kind, date, amount, note=""):
        return Operation.objects.create(desk=desk, category=category, kind=kind, account=Account.BANK, date=date,
                                        amount=D(amount), note=note)  # fmt: skip

    add(opening, Kind.INCOME, day(2026, 4, 1), "12000000")  # 1 000 000 + March's 11 000 000
    add(imports, Kind.EXPENSE, day(2026, 4, 2), "120000000", "00611 Резервирование сум ср-в для конв 10 000.00")
    add(export, Kind.INCOME, day(2026, 4, 21), "60000000", "00668 PS сум экв от продажи своб.в/с по курсу 12000")
    Company.objects.create(name="Asr Wholesale", report_code=D("105.1"))
    return desk


def test_the_sub_accounts_reconcile_and_the_bank_lines_become_transfers(bank_desk):
    before = balances(bank_desk.operations.all())[Account.BANK]
    result = fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    after = balances(bank_desk.operations.all())
    assert after[Account.BANK] == before  # the April lines changed kind, not amount; March adds up to the opening
    assert {account: after[account] for account in fin_turnover.SHEETS.values()} == dict.fromkeys(
        fin_turnover.SHEETS.values(), 0
    )
    assert result.converted == 2 and result.opening_moved and result.problems == []
    assert result.main_months == [day(2026, 3, 1)]
    assert result.missing_codes == {D(142)}
    reservation = bank_desk.operations.get(date=day(2026, 4, 2), account=Account.BANK)
    assert (reservation.kind, reservation.to_account) == (Kind.TRANSFER, Account.BANK_BLOCK)
    sale = bank_desk.operations.get(date=day(2026, 4, 21))
    assert (sale.kind, sale.account, sale.amount, sale.to_amount) == (
        Kind.TRANSFER, Account.BANK_EXPORT, D(5000), D(60000000))  # fmt: skip
    rub = bank_desk.operations.get(kind=Kind.TRANSFER, to_account=Account.BANK_RUB)
    assert (rub.amount, rub.to_amount, rub.rate) == (D(15000000), D(100000), D(150))
    paid = bank_desk.operations.get(account=Account.BANK_USD, kind=Kind.EXPENSE, date=day(2026, 4, 5))
    assert paid.partner.report_code == D("105.1") and paid.category.name == "Импорт поставщики"
    assert bank_desk.operations.get(account=Account.BANK_USD, date=day(2026, 3, 15)).category.report_line.code == 59
    customer = bank_desk.operations.get(date=day(2026, 3, 5))
    assert customer.counterparty.inn == "301234567" and customer.kind == Kind.INCOME


def test_loading_again_adds_nothing(bank_desk):
    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    count = Operation.objects.count()
    again = fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    assert Operation.objects.count() == count and again.total == 0 and again.converted == 0


def test_rub_in_usd_through_uzs(bank_desk):
    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    paid = bank_desk.operations.get(account=Account.BANK_RUB, kind=Kind.EXPENSE)
    assert expenses.usd_of(paid, expenses.Rates()) == D(1250)  # 100 000 RUB × 150 / 12 000


def test_a_statement_reservation_is_a_transfer_and_takes_over_a_loaded_one(bank_desk):
    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    loaded = bank_desk.operations.get(source__startswith="fin:", account=Account.BANK, date=day(2026, 3, 10))
    purpose = "00611 Резервирование сум ср-в для конв 2 000.00 Доллар США"
    lines = [
        bank.StatementLine(row=1, posted_at=at(day(2026, 3, 10)), reference=OURS, debit=D(24000000), purpose=purpose),
        bank.StatementLine(row=2, posted_at=at(day(2026, 5, 6)), reference=OURS, debit=D(7000000), purpose=purpose),
    ]
    report = bank.record_lines(bank_desk, lines)
    loaded.refresh_from_db()
    assert loaded.source.startswith("bank:") and report.duplicates == 1 and report.created == 1
    new = bank_desk.operations.get(date=day(2026, 5, 6))
    assert (new.kind, new.to_account, new.to_amount) == (Kind.TRANSFER, Account.BANK_BLOCK, D(7000000))


def test_the_upload_on_the_bank_page(client, finance, bank_desk):
    client.force_login(finance)
    url = reverse("cashbook:fin_turnover_upload", kwargs={"desk": "bank"})
    upload = SimpleUploadedFile("Фин оборот 10 2026.xlsx", workbook().getvalue())
    page = client.post(url, {"file": upload}, follow=True).content.decode()
    assert "«Фин оборот»" in page and "142" in page
    assert bank_desk.operations.filter(account=Account.BANK_RUB).exists()
    wrong = SimpleUploadedFile("other.xlsx", BytesIO(b"not excel").getvalue())
    assert "«Asia»" in client.post(url, {"file": wrong}, follow=True).content.decode()


def test_counterparties_met_only_on_transfers_need_no_article(bank_desk):
    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    waiting = set(bank.unclassified_counterparties().values_list("name", flat=True))
    assert 'ООО "КЛИЕНТ"' in waiting  # a statement line of March, classified by its article
    assert "BANK OF NEW YORK MELLON" not in waiting  # only on «Азия USD» rows, classified by their код
    assert 'OOO "BON NATURAL DRINK"' not in waiting  # only on reservations: transfers


def test_one_account_of_the_bank_and_quick_periods(client, finance, bank_desk):
    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    client.force_login(finance)
    url = reverse("cashbook:operations", kwargs={"desk": "bank"})
    page = client.get(url, {"account": Account.BANK_RUB, "date_from": "2026-03-01", "date_to": "2026-03-31"})
    assert [account["value"] for account in page.context["accounts"]] == [Account.BANK_RUB]  # its columns only
    tiles = {account["value"]: account for account in page.context["balance_accounts"]}
    assert len(tiles) == 5 and tiles[Account.BANK_RUB]["active"]  # main, block, USD, export, RUB
    assert "account=" not in tiles[Account.BANK_RUB]["url"] and "account=bank_usd" in tiles[Account.BANK_USD]["url"]
    assert [row.operation.date for row in page.context["ledger"].rows] == [day(2026, 3, 20), day(2026, 3, 21)]
    assert all("account=bank_rub" in period["url"] for period in page.context["periods"])


def test_the_turnover_by_code_and_account(client, finance, bank_desk):
    """October-style: each code on each account in USD, out − in; the balances close."""
    from finance_saber.reporting import turnover

    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    report = turnover.build(day(2026, 4, 1))
    keys = {column.key: column for column in report.columns}
    rows = {row.code: row for _group, items in report.groups for row in items}
    usd = f"{bank_desk.pk}:{Account.BANK_USD}"
    assert usd in keys and f"{bank_desk.pk}:{Account.BANK_BLOCK}" in keys
    assert rows[D("105.1")].cells[usd] == D(10000)  # the import supplier paid from the USD account, by its code
    assert rows[70].total == 0  # a conversion: out of the block, into the USD account, the same dollars
    for column in report.columns:  # opening − (out − in) − exchange difference = closing
        assert column.opening - report.total[column.key] - report.fx[column.key] == column.closing
    client.force_login(finance)
    page = client.get(reverse("reporting:turnover"), {"month": "2026-04"})
    assert page.status_code == 200 and "ASR" in page.content.decode().upper()


def test_the_turnover_folds_into_groups_with_subtotals(client, finance, bank_desk):
    """Each group carries its money per account (what a folded group shows); the desks head their accounts."""
    from finance_saber.reporting import turnover

    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    report = turnover.build(day(2026, 4, 1))
    for group, (label, rows) in zip(report.sections, report.groups, strict=True):
        assert group.label == label and group.rows == rows
        for column in report.columns:
            assert group.cells[column.key] == sum((row.cells[column.key] for row in rows), D(0))
    assert sum(group.total for group in report.sections) == report.grand_total
    assert sum(count for _desk, count in report.desks) == len(report.columns)
    assert all(column.short for column in report.columns)
    client.force_login(finance)
    content = client.get(reverse("reporting:turnover"), {"month": "2026-04"}).content.decode()
    assert content.count('class="tv-section collapsed"') == len(report.sections)
    assert "data-tv-search" in content and "js/turnover.js" in content


def test_the_bank_fits_one_column_per_kind_and_tiles_show_what_passed(client, finance, bank_desk):
    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    client.force_login(finance)
    url = reverse("cashbook:operations", kwargs={"desk": "bank"})
    page = client.get(url, {"date_from": "2026-04-01", "date_to": "2026-04-30"})
    assert page.context["compact"]  # five accounts: one column each for in, out and balance
    html = page.content.decode()
    assert "UZS → Блок" in html  # a reservation, its accounts beside it
    assert page.context["ledger"].income_total[Account.BANK_BLOCK] == D(120000000)  # shown under the 0 balance
    single = client.get(url, {"date_from": "2026-04-01", "date_to": "2026-04-30", "account": Account.BANK_USD})
    assert not single.context["compact"]  # one account chosen: its own columns
    assert not client.get(reverse("cashbook:operations", kwargs={"desk": "bon"})).context["compact"]


def test_another_organisations_desk_stays_out_of_the_reports(bank_desk):
    """Инкасса & Розница: kept in the cash book, but not BON's money — not in «Оборот» nor the expenses."""
    from finance_saber.reporting import expenses, turnover

    inkassa = CashDesk.objects.get(slug="inkassa")
    assert not inkassa.in_fin_turnover
    food = Category.objects.get_or_create(
        article=Article.objects.get_or_create(name="Т Питание", defaults={"kind": "expense"})[0], name="Питание"
    )[0]
    Operation.objects.create(desk=inkassa, category=food, kind=Kind.EXPENSE, account=inkassa.accounts[0],
                             date=day(2026, 4, 3), amount=D(1200000))  # fmt: skip
    report = turnover.build(day(2026, 4, 1))
    assert all(column.desk != inkassa for column in report.columns)
    assert all(row.empty for _group, rows in report.groups for row in rows if row.label == "Питание")
    assert not expenses.category_totals(day(2026, 4, 1), day(2026, 4, 30)).get(food.pk)


def test_the_workbooks_rates_come_with_it_and_a_taken_over_row_isnt_added_again(bank_desk):
    """«Курс» fills Курсы валют; a row the bank statement took over (another key) is still recognised."""
    book = openpyxl.load_workbook(workbook())
    rates = book.create_sheet("Курс")
    rates.append([None, "№", "Дата ", "Курс"])
    rates.append([None, 1, datetime.datetime(2026, 4, 2), 11950])
    rates.append([None, 2, datetime.datetime(2026, 5, 2), 11950])  # after the workbook's month: a person fills it
    rates.append([None, 1500, datetime.datetime(2026, 4, 3), None])  # no rate: its row number isn't one
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    result = fin_turnover.load(fin_turnover.read(buffer), bank_desk)
    assert result.rates == 1 and ExchangeRate.objects.get(date=day(2026, 4, 2)).rate == D(11950)
    assert not ExchangeRate.objects.filter(date__gt=day(2026, 4, 2)).exists()
    paid = bank_desk.operations.get(account=Account.BANK_USD, kind=Kind.EXPENSE, date=day(2026, 4, 5))
    paid.source = "bank:taken-over-by-the-statement"
    paid.save(update_fields=["source"])
    buffer.seek(0)
    again = fin_turnover.load(fin_turnover.read(buffer), bank_desk)
    assert again.total == 0 and bank_desk.operations.filter(account=Account.BANK_USD, date=day(2026, 4, 5)).count() == 1


def test_the_bank_lines_take_the_codes_of_asia_and_counterparties_learn_them(bank_desk):
    """March's customer payment coded 82 (a company) and a bank fee coded 28 (a report line)."""
    from finance_saber.cashbook.models import Counterparty
    from finance_saber.reporting.models import ReportLine

    ou7 = Company.objects.create(name="OU7", report_code=D(82))
    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)  # March's «Asia» rows recorded as bank lines
    line = bank_desk.operations.get(date=day(2026, 3, 5))
    counterparty = Counterparty.objects.get(pk=line.counterparty_id)
    assert counterparty.company == ou7 and line.category.name == "Месный продажа"
    assert counterparty.category == line.category  # remembered: its next lines go there
    assert ReportLine.objects.get(code=110).section == "settlements"  # ойлик: «Дт-Кт прочие»


def test_a_turnover_row_opens_its_operations(client, finance, bank_desk):
    """Clicking a company shows the bank and cash operations with it; they add up to its row."""
    from finance_saber.reporting import turnover

    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    report = turnover.build(day(2026, 4, 1))
    row = next(row for _group, rows in report.groups for row in rows if row.code == D("105.1"))
    assert turnover.find(report, row.slug) is row
    assert sum((entry.total for entry in row.entries), D(0)) == row.total
    client.force_login(finance)
    page = client.get(reverse("reporting:turnover"), {"month": "2026-04"}).content.decode()
    assert reverse("reporting:turnover_detail") in page
    detail = client.get(reverse("reporting:turnover_detail"), {"month": "2026-04", "row": row.slug})
    assert detail.status_code == 200
    assert len(detail.context["entries"]) == len(row.entries) and detail.context["row"].total == row.total
    missing = client.get(reverse("reporting:turnover_detail"), {"month": "2026-04", "row": "company:999"})
    assert missing.status_code == 404


def test_every_month_has_the_same_rows_and_new_ones_join_by_themselves(bank_desk):
    """Only the figures change from month to month; a line or a company code added later gets its row."""
    from finance_saber.cashbook.models import Company
    from finance_saber.reporting import turnover
    from finance_saber.reporting.models import ReportLine, Section

    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    # (An article not linked to a line yet shows only while it has money: it is a thing to fix, not a row.)
    slugs = lambda report: [row.slug for _g, rows in report.groups for row in rows if row.key[0] != "category"]  # noqa: E731
    april, may = turnover.build(day(2026, 4, 1)), turnover.build(day(2026, 5, 1))
    assert slugs(april) == slugs(may)
    assert all(row.empty for _group, rows in may.groups for row in rows)
    line = ReportLine.objects.create(section=Section.SUPPLIERS, group="Импорт", name="Новый импортёр", position=999)
    Company.objects.create(name="NEW LOCAL MCHJ", report_code=D("149.5"))
    rows = {row.slug: row for _group, items in turnover.build(day(2026, 5, 1)).groups for row in items}
    assert rows[f"line:{line.pk}"].subgroup == "Импорт"
    assert rows["company:149.5"].label == "NEW LOCAL MCHJ"


def test_with_no_opening_in_the_bank_the_earlier_months_bring_it(bank_desk):
    """«Банк» started from its first statement with no opening balance: «Asia»'s opening and its earlier months
    become it — the server's case, where loading stopped with «≠ —»."""
    bank_desk.operations.filter(category__article__name="Начальный остаток").delete()
    result = fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    assert result.problems == [] and result.main_months == [day(2026, 3, 1)]
    opening = bank_desk.operations.get(source__startswith="fin:bank:opening:")
    assert (opening.date, opening.amount, opening.note) == (
        day(2026, 2, 28),
        D(1000000),
        "Начальный остаток из «Фин оборот»",
    )
    assert not opening.category.article.in_cash_flow
    # At April's start the books hold what the workbook does: 1 000 000 + March's 50 000 000 − 39 000 000.
    assert balances(bank_desk.operations.filter(date__lt=day(2026, 4, 1)))[Account.BANK] == D(12000000)


def test_earlier_months_in_a_closed_period_are_not_loaded_but_said(bank_desk):
    from finance_saber.production.models import ClosedPeriod

    bank_desk.operations.filter(category__article__name="Начальный остаток").delete()
    ClosedPeriod.objects.create(closed_until=day(2026, 3, 5))  # «Asia»'s first row
    result = fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    assert any("закрыт" in text for _sheet, _row, text in result.problems)
    assert not bank_desk.operations.filter(source__startswith="fin:bank:opening:").exists()
    assert not bank_desk.operations.filter(date=day(2026, 3, 5)).exists()  # «Asia»'s own rows wait


def test_asia_is_the_bank_statement_for_every_month_without_one(bank_desk):
    """No statement loaded at all: «Asia» is the main account's statement, its codes giving the categories."""
    bank_desk.operations.all().delete()
    result = fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    assert not [text for _sheet, _row, text in result.problems if "Asia" in text]
    assert result.main_months == [day(2026, 3, 1), day(2026, 4, 1)]
    assert bank_desk.operations.get(source__startswith="fin:bank:opening:").amount == D(1000000)
    customer = bank_desk.operations.get(date=day(2026, 3, 5))
    assert customer.counterparty.inn == "301234567" and customer.kind == Kind.INCOME
    # April's reservation is one transfer to the block, not a second line of the main account.
    april = bank_desk.operations.filter(date=day(2026, 4, 2), account=Account.BANK)
    assert [(operation.kind, operation.to_account) for operation in april] == [(Kind.TRANSFER, Account.BANK_BLOCK)]
    again = fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    assert again.created[fin_turnover.MAIN_SHEET] == 0


def test_asia_against_the_bank_month_by_month(client, finance, bank_desk):
    """After loading, what «Asia» has that the bank lacks and the other way round, a few days' shift aside."""
    fin_turnover.load(fin_turnover.read(workbook()), bank_desk)
    paid = bank_desk.operations.get(date=day(2026, 3, 5))
    paid.delete()  # the bank never got it
    stray = Operation.objects.create(desk=bank_desk, category=paid.category, kind=Kind.EXPENSE, account=Account.BANK,
                                     date=day(2026, 3, 7), amount=D(777))  # fmt: skip
    shifted = bank_desk.operations.get(date=day(2026, 3, 10), account=Account.BANK)
    shifted.date = day(2026, 3, 12)  # the bank dates the reservation two days later
    shifted.save()
    check = fin_turnover.reconcile(fin_turnover.read(workbook()), bank_desk)
    assert [row.date for row in check.missing] == [day(2026, 3, 5)]
    sale = bank_desk.operations.get(date=day(2026, 4, 21))  # the sheet here has no «Asia» row for it
    assert check.extra == [stray, sale] and len(check.shifted) == 1
    march, _april = check.differing
    assert (march.month, march.asia_in - march.bank_in, march.asia_out - march.bank_out) == (
        day(2026, 3, 1), D(50000000), D(-777))  # fmt: skip

    client.force_login(finance)
    page = reverse("cashbook:operations", kwargs={"desk": "bank"})
    upload = SimpleUploadedFile("fin.xlsx", workbook().getvalue())
    client.post(reverse("cashbook:fin_turnover_upload", kwargs={"desk": "bank"}), {"file": upload})
    card = client.get(page).context["asia_check"]
    assert ([row.date for row in card["missing"]], card["extra"]) == ([day(2026, 3, 5)], [stray, sale])

    # One click each: the missing row into the bank, filed by its code; the stray cancelled.
    fix = reverse("cashbook:asia_fix", kwargs={"desk": "bank"})
    client.post(fix, {"row": card["missing"][0].number})
    added = bank_desk.operations.posted().get(date=day(2026, 3, 5))
    assert added.kind == Kind.INCOME and added.counterparty.inn == "301234567"
    client.post(reverse("cashbook:operation_cancel", kwargs={"desk": "bank", "pk": stray.pk}), {"next": page})
    card = client.get(page).context["asia_check"]
    assert (card["missing"], card["extra"]) == ([], [sale])
    client.post(fix, {"hide": "1"})
    assert client.get(page).context["asia_check"] is None
