"""The balance sheet (Form №1): each line from the system, the typed lines, line 650 balancing it, a closed month
keeping its figures, the workbook's «Баланс» beside it, and a day of an open month."""

import datetime
from decimal import Decimal
from io import BytesIO, StringIO

import openpyxl
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.urls import reverse

from finance_saber.cashbook.models import Account, Article, CashDesk, Category, Company, ExchangeRate, Kind, Operation
from finance_saber.production.models import Material, Product
from finance_saber.reporting import balance_sheet, stock_zone
from finance_saber.reporting.models import BalanceClose, BalanceInput, BalanceWorkbook
from finance_saber.settlements.models import DtKtEntry, DtKtRow, EntryKind, Section

D = Decimal
OCT, END = datetime.date(2026, 10, 1), datetime.date(2026, 10, 31)


@pytest.fixture
def books(db, monkeypatch):
    """The bank has 12 000 000 UZS ($1 000 at 12 000); a group firm owes us $5 000; a raw material supplier is owed
    $2 000; stock is $3 000 of materials and $4 000 of goods; the capital is typed as $6 000."""
    ExchangeRate.objects.create(date=OCT, rate=D(12000))
    category = Category.objects.create(article=Article.objects.create(name="Т Прочие", kind="income"), name="Т Прочие")
    Operation.objects.create(desk=CashDesk.objects.get(slug="bank"), category=category, kind=Kind.INCOME,
                             account=Account.BANK, date=datetime.date(2026, 10, 5), amount=D(12_000_000))  # fmt: skip
    group = DtKtRow.objects.create(section=Section.GROUP, name="Т Группа", opening_month=OCT, opening=D(5000))
    supplier = DtKtRow.objects.create(section=Section.LOCAL, name="Т Поставщик", opening_month=OCT)
    DtKtEntry.objects.create(row=supplier, month=OCT, kind=EntryKind.OTHER, credit=D(2000))
    BalanceInput.objects.create(month=OCT, code="440", amount=D(6000))
    tea = Product.objects.create(name="Т Чай Баланс", volume=D("0.45"))
    sugar = Material.objects.create(name="Т Сахар Баланс", unit="кг")

    class Zone:
        has_opening = True  # the month's opening: zero (no opening cells)
        goods = stock_zone.Block(
            stock_zone.PRODUCTS,
            [stock_zone.Line(item=tea, target=stock_zone.PRODUCTS, closing=stock_zone.Cell(D(10), D(4000)))],
        )
        materials = stock_zone.Block(
            stock_zone.MATERIALS,
            [stock_zone.Line(item=sugar, target=stock_zone.MATERIALS, closing=stock_zone.Cell(D(10), D(3000)))],
        )

    monkeypatch.setattr(stock_zone, "build", lambda *args, **kwargs: Zone())
    return {"group": group, "supplier": supplier, "company": Company}


def test_each_line_from_its_source_and_650_balancing(books):
    figures = balance_sheet.compute(END)
    assert figures["360"] == D(1000) and figures["330"] == D(1000)
    assert figures["150"] == D(3000) and figures["180"] == D(4000) and figures["140"] == D(7000)
    assert figures["250"] == D(5000) and figures["640"] == D(2000)
    assert figures["430"] == D(13000)  # 7 000 stock + 5 000 receivable + 1 000 cash
    assert figures["440"] == D(6000)
    assert figures["650"] == D(13000) - D(6000) - D(2000)  # what balances it
    assert figures["750"] == figures["430"]


def test_a_typed_balance_stands_until_typed_again_a_flow_does_not(books):
    BalanceInput.objects.create(month=OCT, code="100", amount=D(500))
    BalanceInput.objects.create(month=OCT, code="105", amount=D(100))
    BalanceInput.objects.create(month=OCT, code="110", amount=D(20))
    october = balance_sheet.compute(END)
    assert october["120"] == D(580)
    november = balance_sheet.typed(datetime.date(2026, 11, 1))
    assert november["440"] == D(6000) and "105" not in november and "110" not in november
    assert balance_sheet._fixed_end(datetime.date(2026, 11, 1)) == D(580)  # carried, nothing added or worn


def test_closing_keeps_the_figures_and_the_workbook_sits_beside(client, finance, superuser, books):
    url = reverse("reporting:balance_sheet")
    client.force_login(finance)
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Баланс"
    sheet.append(["", "АКТИВЫ", "№стр", "На начало", "На конец"])
    sheet.append(["", "Денежные средства на расчетном счете", "360", 500, 1000])
    sheet.append(["", "ВСЕГО ПО АКТИВУ БАЛАНСА", "430", 9000, 12000])
    data = BytesIO()
    book.save(data)
    client.post(url + "?month=2026-10", {"action": "workbook", "file": SimpleUploadedFile("b.xlsx", data.getvalue())})
    assert BalanceWorkbook.objects.filter(month=OCT).count() == 2
    page = client.get(url, {"month": "2026-10"})
    items = page.context["sheet"].items
    assert items["360"].workbook_end == D(1000) and items["360"].difference == 0
    assert items["430"].difference == D(1000)
    # The opening from the workbook: September closed with its «На начало».
    client.post(url + "?month=2026-10", {"action": "opening"})
    assert BalanceClose.objects.get(month=datetime.date(2026, 9, 1)).figures["430"] == "9000.00"
    october = client.get(url, {"month": "2026-10"}).context["sheet"]
    # The opening comes from the sources (no money in the bank yet on 30.09); the closed 500 is shown beside it.
    assert october.items["360"].start == 0 and october.items["360"].closed_start == D(500)
    assert october.opening_differences and october.check == "warn"
    # Closed, the month keeps its figures even when a document changes.
    client.post(url + "?month=2026-10", {"action": "close"})
    DtKtEntry.objects.filter(row=books["supplier"]).update(credit=D(9999))
    assert client.get(url, {"month": "2026-10"}).context["sheet"].items["640"].end == D(2000)
    client.post(url + "?month=2026-10", {"action": "reopen", "note": "fix"})  # finance can't reopen
    assert client.get(url, {"month": "2026-10"}).context["sheet"].items["640"].end == D(2000)
    client.force_login(superuser)
    client.post(url + "?month=2026-10", {"action": "reopen"})  # without a reason: refused
    assert BalanceClose.objects.filter(month=OCT).exists()
    client.post(url + "?month=2026-10", {"action": "reopen", "note": "a wrong invoice"})
    assert client.get(url, {"month": "2026-10"}).context["sheet"].items["640"].end == D(9999)
    assert not balance_sheet.locked(OCT) and balance_sheet.locked(datetime.date(2026, 9, 1))  # up to the 30th


def test_a_closed_month_cant_be_changed(client, finance, books):
    """Closing the month on the balance sheet closes the period: the month's «Дт-Кт» entries, cash operations and
    typed lines can't be saved or deleted; the next month's can; saving one unchanged (an import again) is fine."""
    from finance_saber.production.periods import PeriodClosed

    client.force_login(finance)
    page = client.get(reverse("reporting:balance_sheet"), {"month": "2026-10"}).content.decode()
    assert 'id="close-month-modal"' in page
    client.post(reverse("reporting:balance_sheet") + "?month=2026-10", {"action": "close"})
    assert balance_sheet.locked(OCT)
    entry = DtKtEntry.objects.filter(row=books["supplier"], month=OCT).first()
    entry.save()  # unchanged
    entry.credit += 1
    with pytest.raises(PeriodClosed), transaction.atomic():
        entry.save()
    with pytest.raises(PeriodClosed), transaction.atomic():
        DtKtEntry.objects.filter(row=books["supplier"], month=OCT).delete()
    with pytest.raises(PeriodClosed), transaction.atomic():
        DtKtEntry.objects.create(row=books["supplier"], month=OCT, kind=EntryKind.FX, credit=D(1))
    DtKtEntry.objects.create(row=books["supplier"], month=datetime.date(2026, 11, 1), kind=EntryKind.FX, credit=D(1))
    BalanceClose.objects.filter(month=OCT).update(figures={"430": "1.00"})  # closed again: its figures stay
    balance_sheet.close(OCT)
    assert BalanceClose.objects.get(month=OCT).figures == {"430": "1.00"}
    response = client.post(reverse("reporting:balance_sheet") + "?month=2026-10",
                           {"action": "inputs", "input-190": "5"})  # fmt: skip
    assert response.status_code == 302 and not BalanceInput.objects.filter(month=OCT, code="190").exists()


def test_typing_the_figures_and_who_may(client, finance, technologist, books):
    url = reverse("reporting:balance_sheet")
    client.force_login(technologist)
    assert client.get(url).status_code == 403
    client.force_login(finance)
    client.post(url + "?month=2026-10", {"action": "inputs", "input-190": "1 250,50", "input-440": ""})
    assert BalanceInput.objects.get(month=OCT, code="190").amount == D("1250.50")
    assert not BalanceInput.objects.filter(month=OCT, code="440").exists()  # emptied: not typed


def test_a_day_of_an_open_month(client, finance, books):
    client.force_login(finance)
    page = client.get(reverse("reporting:balance_sheet"), {"date": "2026-10-04"})
    sheet = page.context["sheet"]
    assert not sheet.is_month_end and sheet.items["360"].end == 0  # the money came on the 5th
    assert client.get(reverse("reporting:balance_sheet"), {"date": "2026-10-06"}).context["sheet"].items[
        "360"
    ].end == D(1000)


def test_each_figure_opens_the_page_it_comes_from(client, finance, books):
    """Stock → «Остатки в USD» at its block, «Дт-Кт» lines → «Дт-Кт», cash → the cash book up to the day, 650 → the
    P&L; a typed line has no page behind it."""
    client.force_login(finance)
    page = client.get(reverse("reporting:balance_sheet"), {"date": "2026-10-06"})
    items, html = page.context["sheet"].items, page.content.decode()
    assert items["150"].url == reverse("reporting:stock_zone") + "?month=2026-10#sz-materials"
    assert items["180"].url.endswith("#sz-products") and items["640"].url.startswith(reverse("settlements:dtkt"))
    assert items["360"].url == reverse("cashbook:operations", kwargs={"desk": "bank"}) + (
        "?date_from=2026-10-01&date_to=2026-10-06"
    )
    assert "account=card" in items["380"].url and items["650"].url.startswith(reverse("reporting:profit_and_loss"))
    assert items["170"].url == "" and f'href="{items["150"].url}"' in html


def test_fixed_assets_come_from_the_os_register(books):
    """The workbook's «ОС» sheet: each asset's start, what came in, depreciation — lines 100–120 are their sums."""
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "ОС"
    sheet.append(["№", "", "Код", "Наименование ГП", "Из", "Остатка на начало"])
    sheet.append([])
    sheet.append(["", "", "", "", "", 3, None, 1500])  # the totals row: skipped (no name)
    sheet.append(["", "", "", "Чанган", "шт", 3, 500, 1500, None, None, None, None, None, None, 60])
    sheet.append(["", "", "", "Cobalt", "шт", None, None, None, 1, 900, 900])
    sheet.append(["", "", "", "Наименование ГП"])  # the second table: not read
    sheet.append(["", "", "", "Другое", "шт", 1, 1, 777])
    assert balance_sheet.load_fixed_assets(book, OCT) == 2
    figures = balance_sheet.compute(END)
    assert (figures["100"], figures["105"], figures["110"], figures["120"]) == (D(1500), D(900), D(60), D(2340))
    assert balance_sheet.build(END).items["110"].register


def test_the_fixed_assets_page_and_the_links_to_it(client, finance, books):
    from finance_saber.reporting.models import FixedAssetLine

    FixedAssetLine.objects.create(month=OCT, name="Т Чанган", opening=D(1500), depreciation=D(60))
    client.force_login(finance)
    page = client.get(reverse("reporting:fixed_assets"), {"month": "2026-10"})
    assert page.status_code == 200 and page.context["totals"]["closing"] == D(1440)
    balance = client.get(reverse("reporting:balance_sheet"), {"month": "2026-10"}).content.decode()
    assert reverse("reporting:fixed_assets") + "?month=2026-10" in balance
    assert "Т Чанган" not in balance  # the register is on its own page


def test_a_fixed_asset_works_out_as_the_os_sheet():
    """3 cars at 12 635,76 worn 1 579,47 this month: they stand at 36 327,81, 12 109,27 each (one formula for every
    row — the sheet divides by 2 in some)."""
    from finance_saber.reporting.models import FixedAssetLine

    car = FixedAssetLine(name="Чанган", opening_quantity=D(3), opening_price=D("12635.76"), opening=D("37907.28"),
                         depreciation=D("1579.47"))  # fmt: skip
    assert car.average_price == D("12635.76") and car.closing_quantity == 3
    assert car.closing == D("36327.81") and round(car.closing_price, 2) == D("12109.27")


def test_an_asset_paid_from_a_row_credits_it_when_it_comes_in(client, finance, books):
    """A car paid by bank to the «ОС» row (debit) comes in this month: the register credits the row with it, the
    workbook's own figure gives way, and the row is settled."""
    from finance_saber.reporting.models import FixedAssetLine
    from finance_saber.settlements import dtkt

    row = DtKtRow.objects.create(section=Section.OTHER, name="Т ОС", opening_month=OCT, opening=D(900))
    DtKtEntry.objects.create(row=row, month=OCT, kind=EntryKind.SERVICES, credit=D(800), from_workbook=True)
    car = FixedAssetLine.objects.create(month=OCT, name="Т Cobalt", added_quantity=D(1), added=D(900))
    client.force_login(finance)
    client.post(reverse("reporting:fixed_assets") + "?month=2026-10", {"action": "links", f"paid-{car.pk}": row.pk})
    car.refresh_from_db()
    assert car.paid_from == row
    line = next(line for line in dtkt.build(OCT).lines if line.row == row)
    assert line.credit[EntryKind.SERVICES] == D(900) and line.assets_received == D(900) and line.closing == 0
    page = client.get(reverse("reporting:fixed_assets"), {"month": "2026-10"})
    assert page.context["payments"][0]["status"] == "settled"


def test_an_asset_the_workbook_put_in_the_warehouse_is_not_credited_twice(client, finance, books):
    """A press-form prepaid in September (1 781) comes in this October; the workbook credits its supplier's «Склад".
    Linked to that row, the register takes the workbook's place: the row is settled, not owed 1 781 more."""
    from finance_saber.reporting.models import FixedAssetLine
    from finance_saber.settlements import dtkt

    row = DtKtRow.objects.create(section=Section.OTHER, name="Т BOTTLE", opening_month=OCT, opening=D(1781))
    DtKtEntry.objects.create(row=row, month=OCT, kind=EntryKind.WAREHOUSE, credit=D(1781), from_workbook=True)
    FixedAssetLine.objects.create(month=OCT, name="Т Пресс форма", added_quantity=D(1), added=D(1781), paid_from=row)
    line = next(line for line in dtkt.build(OCT).lines if line.row == row)
    assert line.credit[EntryKind.WAREHOUSE] == 0 and line.credit[EntryKind.SERVICES] == D(1781)
    assert line.closing == 0


def test_each_asset_wears_off_by_its_own_life(client, finance, books):
    """A car of 24 months and a refrigerator of 60: each its own charge; without a life, the sheet's figure."""
    from finance_saber.reporting.models import FixedAssetLine

    car = FixedAssetLine.objects.create(month=OCT, name="Т Машина", opening=D(2400), sheet_depreciation=D(50))
    fridge = FixedAssetLine.objects.create(month=OCT, name="Т Холодильник", opening=D(3000), sheet_depreciation=D(7))
    client.force_login(finance)
    client.post(reverse("reporting:fixed_assets") + "?month=2026-10", {
        "action": "links", f"life-{car.pk}": "24", f"cost-{car.pk}": "", f"life-{fridge.pk}": "60",
        f"cost-{fridge.pk}": "3 600",
    })  # fmt: skip
    car.refresh_from_db()
    fridge.refresh_from_db()
    assert car.depreciation == D(100)  # 2 400 ÷ 24
    assert fridge.depreciation == D(60) and fridge.cost == D(3600)  # 3 600 ÷ 60
    client.post(reverse("reporting:fixed_assets") + "?month=2026-10", {"action": "links", f"life-{car.pk}": ""})
    car.refresh_from_db()
    assert car.depreciation == D(50)  # no life: the sheet's
    assert balance_sheet.compute(END)["110"] == D(110)


def test_the_day_is_worked_out_automatically(client, finance, books):
    """build_due works out today's balance sheet and P&L (and yesterday's), again only once an hour; a closed
    month's days are left as they were; the pages show the month day by day."""
    from django.core.management import call_command
    from django.utils import timezone

    from finance_saber.reporting import daily
    from finance_saber.reporting.models import DailyReport

    now = timezone.make_aware(datetime.datetime(2026, 10, 20, 10, 0))
    assert daily.build_due(now) == [datetime.date(2026, 10, 19), datetime.date(2026, 10, 20)]
    report = DailyReport.objects.get(day=datetime.date(2026, 10, 20))
    assert "430" in report.balance and "200" in report.pnl
    assert daily.build_due(now + datetime.timedelta(minutes=30)) == []  # not an hour yet
    DailyReport.objects.filter(day=datetime.date(2026, 10, 20)).update(built_at=now)
    assert daily.build_due(now + datetime.timedelta(hours=1)) == [datetime.date(2026, 10, 20)]
    call_command("build_daily_reports", "--from", "2026-10-01", "--to", "2026-10-03", stdout=StringIO())
    assert DailyReport.objects.filter(day__month=10).count() == 5
    client.force_login(finance)
    for name in ("reporting:balance_sheet", "reporting:profit_and_loss"):
        page = client.get(reverse(name), {"month": "2026-10"})
        assert len(page.context["history"]) == 5 and 'id="daily-history"' in page.content.decode()
    balance_sheet.close(OCT)
    DailyReport.objects.all().delete()
    later = timezone.make_aware(datetime.datetime(2026, 11, 1, 3, 0))
    assert daily.build_due(later) == [datetime.date(2026, 11, 1)]  # 31 October is closed


def test_assets_against_liabilities(client, finance, books):
    """Worked out, the sheet balances (650 balances it) and says so; a closed month whose kept figures don't balance
    is shown as not balancing, with the difference, in that month and as the next month's opening."""
    client.force_login(finance)
    url = reverse("reporting:balance_sheet")
    page = client.get(url, {"month": "2026-10"})
    sheet = page.context["sheet"]
    assert sheet.balanced and sheet.difference == 0 and sheet.check == "ok" and "bs-check-ok" in page.content.decode()
    BalanceClose.objects.create(month=OCT, figures={"360": "123.00", "430": "1000.00", "750": "990.00"})
    sheet = client.get(url, {"month": "2026-10"}).context["sheet"]
    assert not sheet.balanced and sheet.difference == D(10) and sheet.check == "bad"
    november = client.get(url, {"month": "2026-11"})  # its opening from the sources: the bank's 1 000, not 123
    sheet = november.context["sheet"]
    assert sheet.items["360"].start == D(1000) and sheet.items["360"].closed_start == D(123)
    assert sheet.check == "warn" and "bs-check-warn" in november.content.decode()
    assert sheet.items["360"].start_url.startswith(reverse("cashbook:operations", kwargs={"desk": "bank"}))


def test_a_month_before_the_system_ends_where_the_next_one_opens(monkeypatch, client, finance, books):
    """September has no sources in the system: closed (again), it takes October's opening from the sources, not
    zeros; its figures open October's pages."""
    from finance_saber.reporting import pnl

    monkeypatch.setattr(pnl, "counted", lambda month: month >= OCT)
    sep = datetime.date(2026, 9, 1)
    balance_sheet.close(sep)
    assert BalanceClose.objects.get(month=sep).figures == {
        code: str(value) for code, value in balance_sheet.opening(OCT).items()
    }
    client.force_login(finance)
    sheet = client.get(reverse("reporting:balance_sheet"), {"month": "2026-09"}).context["sheet"]
    assert sheet.items["150"].url == reverse("reporting:stock_zone") + "?month=2026-10#sz-materials"
    assert not client.get(reverse("reporting:balance_sheet"), {"month": "2026-10"}).context["sheet"].opening_differences


def test_the_register_runs_month_to_month(client, finance, books):
    """October's register: November opens at its closing (carried, depreciation going on straight-line) and counts
    in the balance sheet; September (before it) ends where October opens; saving October brings its closing over
    to a stored November; November can be kept as its own register."""
    from finance_saber.reporting import register
    from finance_saber.reporting.models import FixedAssetLine

    nov = datetime.date(2026, 11, 1)
    car = FixedAssetLine.objects.create(month=OCT, position=1, name="Т Чанган", opening_quantity=D(3),
                                        opening_price=D(1000), opening=D(3000), useful_life=30)  # fmt: skip
    car.work_out_depreciation()
    car.save()
    FixedAssetLine.objects.create(month=OCT, position=2, name="Т Паддон", opening=D(50), sheet_depreciation=D(5),
                                  depreciation=D(5))  # fmt: skip
    lines, source = register.register(nov)
    assert source == register.CARRIED and [line.opening for line in lines] == [D(2900), D(45)]
    assert [line.depreciation for line in lines] == [D(100), D(5)]  # 3 000 ÷ 30 each month; the sheet's 5 goes on
    assert balance_sheet.fixed_assets(nov) == {"100": D(2945), "105": 0, "106": 0, "110": D(105)}
    september, source = register.register(datetime.date(2026, 9, 1))
    assert source == register.FROM_NEXT and sum(line.closing for line in september) == D(3050)
    assert register.keep(nov) == 2 and register.register(nov)[1] == register.STORED
    client.force_login(finance)
    client.post(reverse("reporting:fixed_assets") + "?month=2026-10", {"action": "links", f"life-{car.pk}": "15"})
    kept = FixedAssetLine.objects.get(month=nov, name="Т Чанган")
    assert kept.opening == D(2800)  # October now wears off 200: November opens at 2 800
    page = client.get(reverse("reporting:fixed_assets"), {"month": "2026-09"})
    assert page.context["source"] == register.FROM_NEXT and not page.context["editable"]


def test_the_first_register_month_opening_is_corrected_in_the_system(client, finance, books):
    """October is the register's first month: an asset's opening is corrected on the page (its price follows, the
    month's closing too) and November opens at it; a month after it opens at the previous closing, not typed."""
    from finance_saber.reporting import register
    from finance_saber.reporting.models import FixedAssetLine

    car = FixedAssetLine.objects.create(month=OCT, position=1, name="Т Чанган", opening_quantity=D(3),
                                        opening_price=D(1000), opening=D(3000))  # fmt: skip
    url = reverse("reporting:fixed_assets")
    client.force_login(finance)
    page = client.get(url, {"month": "2026-10"})
    assert page.context["opening_editable"] and f'name="opening-{car.pk}"' in page.content.decode()
    client.post(url + "?month=2026-10", {"action": "links", f"opening-{car.pk}": "3 842,40"})
    car.refresh_from_db()
    assert (car.opening, round(car.opening_price, 2)) == (D("3842.40"), D("1280.80"))
    nov_lines, source = register.register(datetime.date(2026, 11, 1))
    assert source == register.CARRIED and nov_lines[0].opening == D("3842.40")
    register.keep(datetime.date(2026, 11, 1))
    assert not client.get(url, {"month": "2026-11"}).context["opening_editable"]  # November opens at October's end


def test_fixed_asset_lines_have_no_opening_of_their_own():
    """Lines 100–110 are the month's own figures: no «На начало», no change; line 120 carries the previous end."""
    from finance_saber.reporting.balance_sheet import Item

    for code in ("100", "105", "106", "110"):
        item = Item(code, "", "flow", end=Decimal("10"))
        assert item.of_the_month and item.change is None
    item = Item("120", "", "fixed_end", end=Decimal("10"), start=Decimal("12"))
    assert not item.of_the_month and item.change == Decimal("-2")
