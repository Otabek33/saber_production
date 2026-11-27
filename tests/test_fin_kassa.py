"""A month of Касса БОН from «Фин оборот»: «Касса» (cash UZS and dollars) and «П-касса» (the card)."""

import datetime
from decimal import Decimal
from io import BytesIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from finance_saber.cashbook import fin_kassa
from finance_saber.cashbook.models import Account, Article, CashDesk, Category, ExchangeRate, Kind, Operation
from finance_saber.reporting.models import ReportLine

D = Decimal
OCT = datetime.date(2026, 10, 1)


def at(day):
    return datetime.datetime(2026, 10, day)


def workbook():
    book = openpyxl.Workbook()
    cash = book.active
    cash.title = "Касса"
    cash.append([])
    cash.append(["месяц", "Дата", "Примечание", "Заявка", "Кто", "Код", "Сум-приход", "Курс приход", "USD-приход",
                 "Приход-USD", "Общ", "сум-расход", "Курс", "USD-расход", "Расход-USD", "Общ", "Сум-остаток", "",
                 "USD-остаток"])  # fmt: skip

    def cash_row(day, note, code, uzs_in=None, usd_in=None, uzs_out=None, usd_out=None, balance=None, usd=None):
        cash.append([10, at(day), note, None, "Офис", code, uzs_in, 12000, None, usd_in, None, uzs_out, 12000, None,
                     usd_out, None, balance, None, usd])  # fmt: skip

    cash_row(2, "офис обед", 7, uzs_out=600_000, balance=400_000, usd=0)
    cash_row(3, "Обмен валюта", 70, uzs_in=1_200_000, usd_out=100, balance=1_600_000, usd=0)
    cash_row(5, "Переброска на карту", 72, uzs_out=1_000_000, balance=600_000, usd=0)
    card = book.create_sheet("П-касса")
    card.append([])
    card.append(["№", "Дата", "Примечание", "От Кого/Кому", "Кол", "Код", "Сум-приход", "Сум-расход", "USD-приход",
                 "USD-расход", "Курс", "Коефф", "Сум-остаток"])  # fmt: skip
    card.append([1, at(5), "Переброска на карту", "", None, 72, 1_000_000, None, None, None, 12000, 1, 1_000_000])
    card.append([2, at(6), "страховка карта", "", None, 38, None, 300_000, None, None, 12000, 1, 700_000])
    buffer = BytesIO()
    book.save(buffer)
    buffer.seek(0)
    return buffer


@pytest.fixture
def desk(db):
    ExchangeRate.objects.create(date=OCT, rate=D(12000))
    desk = CashDesk.objects.get(slug="bon")
    opening = Category.objects.get_or_create(
        article=Article.objects.get_or_create(name="Т Начальный", defaults={"kind": "income"})[0], name="Начальный"
    )[0]
    Operation.objects.create(desk=desk, category=opening, kind=Kind.INCOME, account=Account.CASH_UZS,
                             date=datetime.date(2026, 9, 30), amount=D(1000000))  # fmt: skip
    Operation.objects.create(desk=desk, category=opening, kind=Kind.INCOME, account=Account.CASH_USD,
                             date=datetime.date(2026, 9, 30), amount=D(100))  # fmt: skip
    return desk


def test_a_month_replaced_by_the_sheets(desk):
    some = Category.objects.first()
    earlier = Operation.objects.create(desk=desk, category=some, kind=Kind.EXPENSE, account=Account.CASH_UZS,
                                       date=datetime.date(2026, 10, 2), amount=D(5))  # fmt: skip
    rows, balances = fin_kassa.read(workbook(), OCT)
    result = fin_kassa.load(rows, balances, OCT, desk)
    earlier.refresh_from_db()
    assert earlier.is_cancelled and result.cancelled == 1  # not in the file: kept, struck through
    assert result.duplicates == 0
    october = desk.operations.filter(date__month=10, is_cancelled=False)
    exchange = october.get(kind=Kind.TRANSFER, account=Account.CASH_USD)
    assert (exchange.to_account, exchange.amount, exchange.to_amount) == (Account.CASH_UZS, D(100), D(1200000))
    assert exchange.category.report_line == ReportLine.objects.get(code=70)  # by the row's code
    move = october.get(kind=Kind.TRANSFER, to_account=Account.CARD)
    assert (move.account, move.amount) == (Account.CASH_UZS, D(1000000))  # one transfer for two sheets' rows
    lunch = october.get(kind=Kind.EXPENSE, account=Account.CASH_UZS)
    assert lunch.category.report_line.code == 7  # «Питание»
    assert all(books == in_file for _account, in_file, books in result.checks), result.checks
    again = fin_kassa.load(*fin_kassa.read(workbook(), OCT), OCT, desk)
    assert again.total == result.total and desk.operations.filter(date__month=10, is_cancelled=False).count() == 4


def test_the_upload_on_the_cash_desk(client, finance, desk):
    client.force_login(finance)
    upload = SimpleUploadedFile("Фин оборот.xlsx", workbook().getvalue())
    page = client.post(reverse("cashbook:fin_kassa_upload", kwargs={"desk": "bon"}), {"month": "2026-10",
                       "file": upload}, follow=True)  # fmt: skip
    assert page.status_code == 200 and "Касса" in page.content.decode()
    assert desk.operations.filter(source__startswith="fin-kassa:").count() == 4


def test_what_the_file_repeats_is_removed_as_a_duplicate(desk):
    lunch = Category.objects.get_or_create(
        article=Article.objects.get_or_create(name="Т Питание", defaults={"kind": "expense"})[0], name="Питание"
    )[0]
    twin = Operation.objects.create(desk=desk, category=lunch, kind=Kind.EXPENSE, account=Account.CASH_UZS,
                                    date=datetime.date(2026, 10, 2), amount=D(600000), note="обед")  # fmt: skip
    result = fin_kassa.load(*fin_kassa.read(workbook(), OCT), OCT, desk)
    assert result.duplicates == 1 and result.cancelled == 0
    assert not Operation.objects.filter(pk=twin.pk).exists()
    assert desk.operations.filter(date__month=10, amount=D(600000)).count() == 1
