"""«ОФР» (Form №2): revenue and cost from «Продажа», expenses paid (a line paid with VAT without it) and charged
(typed, else the «Дт-Кт» rows charged to the line, a distributor's services to promotions), taxes, paid out to the
founders, and what is owed to them against the balance sheet."""

import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from finance_saber.cashbook.models import Account, Article, CashDesk, Category, ExchangeRate, Kind, Operation
from finance_saber.reporting import pnl, sales
from finance_saber.reporting.models import BalanceInput, ReportLine
from finance_saber.settlements.models import DtKtEntry, DtKtRow, EntryKind, Section

D = Decimal
OCT = datetime.date(2026, 10, 1)


@pytest.fixture
def month(db, monkeypatch):
    """Rent paid by bank 1 120 000 UZS with VAT ($100 at 12 000, $89.29 without VAT); salaries charged $500 on a
    «Дт-Кт» row; a distributor's services $70; excise $30; depreciation $10; $40 paid to the founders; revenue
    $1 000 with cost $400."""
    ExchangeRate.objects.create(date=OCT, rate=D(12000))
    bank = CashDesk.objects.get(slug="bank")
    rent = ReportLine.objects.get(name="Аренда")
    rent.with_vat = True
    rent.save()
    article = Article.objects.create(name="Т Аренда", kind="expense")
    Operation.objects.create(desk=bank, category=Category.objects.create(article=article, name="Т Аренда",
                             report_line=rent), kind=Kind.EXPENSE, account=Account.BANK,
                             date=datetime.date(2026, 10, 3), amount=D(1_200_000))  # fmt: skip
    founders = ReportLine.objects.filter(section="equity").first()
    payout = Article.objects.create(name="Т Дивиденд", kind="expense")
    Operation.objects.create(desk=bank, category=Category.objects.create(article=payout, name="Т Дивиденд",
                             report_line=founders), kind=Kind.EXPENSE, account=Account.BANK,
                             date=datetime.date(2026, 10, 4), amount=D(480_000))  # fmt: skip
    salaries = DtKtRow.objects.create(section=Section.OTHER, name="Т Ойлик", opening_month=OCT,
                                      expense_line=ReportLine.objects.get(name="Зарплата"))  # fmt: skip
    DtKtEntry.objects.create(row=salaries, month=OCT, kind=EntryKind.SERVICES, credit=D(500))
    excise = DtKtRow.objects.create(section=Section.OTHER, name="Т Акциз", opening_month=OCT,
                                    expense_line=ReportLine.objects.get(name="Акциз"))  # fmt: skip
    DtKtEntry.objects.create(row=excise, month=OCT, kind=EntryKind.OTHER, credit=D(30))
    distributor = DtKtRow.objects.create(
        section=Section.GROUP,
        name="Т Дистрибьютор",
        opening_month=OCT,
        expense_from=DtKtRow.ExpenseFrom.SERVICES,
        expense_line=ReportLine.objects.get(name="Акции, промо, прочие расходы реализации"),
    )
    DtKtEntry.objects.create(row=distributor, month=OCT, kind=EntryKind.SERVICES, credit=D(70))
    DtKtEntry.objects.create(row=distributor, month=OCT, kind=EntryKind.OTHER, credit=D(99))  # not promotions
    BalanceInput.objects.create(month=OCT, code="110", amount=D(10))
    total = sales.Figures(rate=D(12000), units=10, gross=D(12_000_000), usd=D(1000), cost=D(400))
    report = sales.Report(month=OCT, rate=D(12000), organisations=[], products=[], channels=[], total=total)
    monkeypatch.setattr(sales, "build", lambda *args, **kwargs: report)


def test_the_month_line_by_line(month):
    statement = pnl.build(OCT)
    lines = statement.by_code
    assert lines["10"].amount == D(1000) and lines["20"].amount == D(400) and lines["30"].amount == D(600)
    admin = {part.label: part for part in lines["60"].parts}
    assert round(admin["Аренда"].paid, 2) == D("89.29")  # without its 12 % VAT
    assert admin["Зарплата"].charged == D(500) and admin["Зарплата"].source == "dtkt"
    selling = {part.label: part for part in lines["50"].parts}
    assert selling["Акции, промо, прочие расходы реализации"].charged == D(70)  # «Услуги» only, as set
    assert [(row.name, amount) for row, amount in statement.unassigned] == [("Т Дистрибьютор", D(99))]
    other = {part.label: part for part in lines["70"].parts}
    assert other["Амортизация"].charged == D(10)
    assert lines["160"].amount == D(30)
    assert lines["210"].amount == D(40)
    expected = D(600) - (round(admin["Аренда"].paid, 10) + D(500) + D(70) + D(10)) - D(30)
    assert round(lines["200"].amount, 2) == round(expected, 2)
    assert lines["230"].amount == lines["220"].amount + lines["200"].amount - D(40)


def test_the_page(client, finance, technologist, month):
    url = reverse("reporting:profit_and_loss")
    client.force_login(technologist)
    assert client.get(url).status_code == 403
    client.force_login(finance)
    page = client.get(url, {"month": "2026-10"})
    assert page.status_code == 200 and page.context["statement"].by_code["10"].amount == D(1000)


def test_laid_out_as_form_2(month):
    """Each line in its column as the workbook's «ОФР»: income, expense, a result in income, 220 / 230 as debt."""
    lines = pnl.build(OCT).by_code
    assert (lines["10"].column, lines["20"].column, lines["200"].column, lines["230"].column) == (
        "income",
        "expense",
        "income",
        "owed",
    )
    assert lines["200"].result and not lines["10"].result
    assert (lines["10"].number, lines["210"].number, lines["220"].number, lines["230"].number) == (1, 18, 20, 21)


def test_the_previous_month_beside_it(month):
    """September isn't in the system in full: its column is the workbook's «прошлого месяца» figures, loaded with
    October's «ОФР»."""
    from io import BytesIO

    import openpyxl

    from finance_saber.reporting import balance_sheet

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Баланс"
    sheet.append(["", "Денежные средства на расчетном счете", "360", 1, 2])
    pnl_sheet = book.create_sheet("ОФР")
    pnl_sheet.append(["", "Показатели", "Код", "Доходы", "Расходы", "Доходы", "Расходы"])
    pnl_sheet.append([1, "Чистая выручка", 10, 1000, "Х", 800, "Х"])
    pnl_sheet.append([2, "Себестоимость", 20, "Х", 400, "Х", 300])
    data = BytesIO()
    book.save(data)
    data.seek(0)
    balance_sheet.load_workbook(data, OCT)
    statement = pnl.build(OCT)
    lines = statement.by_code
    assert statement.previous_from == "workbook" and statement.previous_month == datetime.date(2026, 9, 1)
    assert lines["10"].previous == D(800) and lines["10"].change == D(200) and lines["10"].change_percent == D(25)
    assert lines["20"].previous == D(300) and lines["10"].workbook == D(1000)


def test_each_line_opens_into_its_sources(month, client, finance):
    lines = pnl.build(OCT).by_code
    assert lines["30"].formula == "10 − 20" and lines["230"].formula == "220 + 200 − 210"
    assert lines["210"].parts and "reports/expenses/detail/" in lines["210"].parts[0].url
    assert lines["220"].parts[0].url.endswith("month=2026-09")
    rent = next(part for part in lines["60"].parts if part.label == "Аренда")
    assert "line=" in rent.url


def test_a_settlement_is_not_listed_to_check(month):
    row = DtKtRow.objects.get(name="Т Дистрибьютор")
    row.expense_line, row.expense_from = None, DtKtRow.ExpenseFrom.NONE
    row.save()
    assert not pnl.build(OCT).unassigned


def test_each_figure_opens_its_page(month, client, finance):
    """Revenue → «Продажа», cost → by product, an expense line → its section of the expenses report, 220 → the
    previous month's balance sheet, 230 → the month's; the previous month's figures to that month's pages."""
    lines = pnl.build(OCT).by_code
    assert lines["10"].url == reverse("reporting:sales") + "?month=2026-10"
    assert lines["10"].previous_url == reverse("reporting:sales") + "?month=2026-09"
    assert lines["20"].url.endswith("&by=products") and lines["60"].url.endswith("#section-admin")
    assert lines["220"].url == reverse("reporting:balance_sheet") + "?month=2026-09"
    assert lines["230"].url == reverse("reporting:balance_sheet") + "?month=2026-10" and lines["30"].url == ""
    client.force_login(finance)
    page = client.get(reverse("reporting:profit_and_loss"), {"month": "2026-10"}).content.decode()
    assert f'href="{lines["10"].url}"' in page
    expenses = client.get(reverse("reporting:expenses"), {"month": "2026-10"}).content.decode()
    assert 'id="section-' in expenses


def test_the_comparative_report(month, monkeypatch, client, finance):
    """A month the system has in full is worked out from it (the P&L's lines, each a link); a month before it comes
    from the workbook's «Срав.таб»; the page and its Excel open."""
    from io import BytesIO

    import openpyxl
    from django.core.files.uploadedfile import SimpleUploadedFile

    from finance_saber.reporting import balance_sheet, comparison, stock_zone

    zone = stock_zone.Zone(OCT, OCT, stock_zone.Block(stock_zone.PRODUCTS, []), stock_zone.Block("materials", []))
    monkeypatch.setattr(stock_zone, "build", lambda *args, **kwargs: zone)
    monkeypatch.setattr(balance_sheet, "figures_at", lambda day: {"430": D(5000), "750": D(5000)})
    monkeypatch.setattr(pnl, "counted", lambda month: month == OCT)
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Срав.таб"
    sheet.append([None, None, "СРАВНИТЕЛЬНЫЙ ОТЧЕТ"])
    sheet.append([])
    sheet.append([])
    sheet.append([None, None, None, 2026, None, datetime.datetime(2026, 9, 6)])
    sheet.append([None, None, "Выручка от реализации у.е.", None, None, 900])
    sheet.append([None, "Кл", "Т Клубника", None, None, 900])
    sheet.append([None, None, "Административные расходы", None, None, 300, 0.33])
    sheet.append([None, None, "Аренда", None, None, 300])
    sheet.append([None, None, "Чистая прибыль у.е.", None, None, 50, 0.055])
    data = BytesIO()
    book.save(data)
    assert comparison.load_workbook(BytesIO(data.getvalue())) == 1
    report = comparison.build([datetime.date(2026, 9, 1), OCT])
    assert report.sources == {datetime.date(2026, 9, 1): "workbook", OCT: "system"}
    rows = {(row.section, row.label): row for row in report.rows}
    revenue, admin, net = rows[("revenue", "")], rows[("admin", "")], rows[("net", "")]
    assert revenue.series[0].value == 900 and revenue.series[1].value == D(1000)
    assert admin.series[0].second == D("0.33") and admin.series[1].value == pnl.build(OCT).by_code["60"].amount
    assert net.series[1].url.startswith(reverse("reporting:profit_and_loss"))
    assert admin.series[1].url.endswith("&open=60#line-60")  # the P&L line opened
    for part in pnl.build(OCT).by_code["60"].parts:  # each line opens where its amount comes from, as the P&L's
        line = rows[("admin", part.label)]
        assert line.series[1].url == (part.source_url or part.url) and line.url == line.series[1].url
    assert rows[("revenue", "Т Клубника")].series == [revenue.series[0].__class__(D(900), None), None]
    client.force_login(finance)
    url = reverse("reporting:comparison")
    page = client.get(url, {"from": "2026-09", "to": "2026-10"})
    assert page.status_code == 200 and "Т Клубника" in page.content.decode()
    assert client.get(url, {"from": "2026-09", "to": "2026-10", "export": "xlsx"}).status_code == 200
    upload = client.post(url, {"file": SimpleUploadedFile("b.xlsx", data.getvalue())})
    assert upload.status_code == 302


def test_the_finance_overview(month, monkeypatch, client, finance, technologist):
    """The finance dashboard: the month's headline figures beside the month before (the workbook's «Срав.таб» for
    a month before the system), each a link; the year's trend; what needs attention; finance only."""
    from finance_saber.reporting import balance_sheet, finance_overview, stock_zone
    from finance_saber.reporting.models import ComparisonFigure

    zone = stock_zone.Zone(OCT, OCT, stock_zone.Block(stock_zone.PRODUCTS, []), stock_zone.Block("materials", []))
    monkeypatch.setattr(stock_zone, "build", lambda *args, **kwargs: zone)
    monkeypatch.setattr(balance_sheet, "build", lambda day: _sheet(day))
    sep = datetime.date(2026, 9, 1)
    for section, value in (("revenue", 900), ("gross", 450), ("net", 50)):
        ComparisonFigure.objects.create(month=sep, section=section, label="", value=D(value))
    overview = finance_overview.build(OCT, finance)
    revenue = overview.tiles[0]
    assert revenue.value == D(1000) and revenue.previous == D(900) and round(revenue.change_display, 1) == D("11.1")
    assert revenue.href.startswith(reverse("reporting:sales"))
    assert overview.chart["labels"][-1] == "09.2026" and overview.chart["sources"][-1] == "workbook"
    lines = overview.statement.by_code
    assert overview.bridge[0][1] == D(1000) and overview.bridge[-1][2] == lines["200"].amount  # revenue → net
    assert len(overview.ratios) == 8 and overview.hero is overview.tiles[2]
    assert overview.customers == [] and overview.concentration["risk"] == "low"  # no customers in this month
    client.force_login(technologist)
    assert client.get(reverse("reporting:finance_overview")).status_code == 403
    client.force_login(finance)
    page = client.get(reverse("reporting:finance_overview"), {"month": "2026-10"})
    assert page.status_code == 200 and "finance-chart-data" in page.content.decode()


def _sheet(day):
    """A balanced sheet of zeros, for the dashboard's tiles."""
    from finance_saber.reporting import balance_sheet

    items = [balance_sheet.Item(code, label, source) for code, label, source in balance_sheet.ASSETS]
    others = [balance_sheet.Item(code, label, source) for code, label, source in balance_sheet.LIABILITIES]
    return balance_sheet.Sheet(day=day, month=day.replace(day=1), is_month_end=True, assets=items, liabilities=others)


def test_each_expense_opens_where_its_amount_comes_from(month, client, finance):
    """Charged by one «Дт-Кт» row: that row; paid only: its operations, the P&L's share (the bank without VAT) on
    the page; the P&L line opens from a link."""
    lines = pnl.build(OCT).by_code
    salaries = next(part for part in lines["60"].parts if part.label == "Зарплата")
    assert salaries.source_url.startswith(reverse("settlements:dtkt_row", args=[salaries.rows[0][0].pk]))
    rent = next(part for part in lines["60"].parts if part.label == "Аренда")
    assert rent.source_url == rent.url  # paid only: its operations
    client.force_login(finance)
    detail = client.get(rent.url)
    assert round(detail.context["in_pnl"], 2) == round(rent.total, 2) and detail.context["total"] == D(100)
    page = client.get(reverse("reporting:profit_and_loss"), {"month": "2026-10", "open": "60"})
    assert 'id="line-60"' in page.content.decode() and page.context["open_line"] == "60"


def test_the_summary_by_criteria(month, monkeypatch, client, finance):
    """«Свод»: the system's month from the P&L and the sales (each figure a link), a month before it from the
    workbook's «Свод»; the worked-out columns the same way for both; a year with its growth over the same months."""
    from io import BytesIO

    import openpyxl
    from django.core.files.uploadedfile import SimpleUploadedFile

    from finance_saber.reporting import stock_zone, summary

    zone = stock_zone.Zone(OCT, OCT, stock_zone.Block(stock_zone.PRODUCTS, []), stock_zone.Block("materials", []))
    monkeypatch.setattr(stock_zone, "build", lambda *args, **kwargs: zone)
    monkeypatch.setattr(pnl, "counted", lambda month: month == OCT)
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Свод"
    sheet.append([None, None, None, "СВОД по критериям"])
    sheet.append([])
    sheet.append([])
    # columns B…W: year, month, the date (D), then E production … W owed to the founders
    oct25 = [900, 100, 0, 800, 0, 400, 0, None, 50, None, 0, 200, 10, 40, None, None, None, 30, 5000]
    sep26 = [1000, 200, 0, 900, 0, 450, 0, None, 60, None, 0, 210, 10, 50, None, None, None, 40, 5100]
    sheet.append([None, 2025, 10, datetime.datetime(2025, 10, 13), *oct25])
    sheet.append([None, 2026, 9, datetime.datetime(2026, 9, 19), *sep26])
    sheet.append([None, 2026, 12, datetime.datetime(2026, 12, 20), *([None] * 18), 5100])  # a month to come: skipped
    data = BytesIO()
    book.save(data)
    assert summary.load_workbook(BytesIO(data.getvalue())) == 2
    years = summary.build(datetime.date(2025, 10, 1), OCT)
    by_month = {m.month: m for year in years for m in year.months}
    september = by_month[datetime.date(2026, 9, 1)]
    assert september.source == "workbook" and september.values["net"] == D(450 - 210 - 10 - 50)
    assert september.values["price_local"] == D("4.5")
    october = by_month[OCT]
    lines = pnl.build(OCT).by_code
    assert october.source == "system" and october.values["net"] == lines["200"].amount
    assert october.urls["revenue_local"].startswith(reverse("reporting:sales"))
    assert years[0].year == 2026 and years[1].year == 2025 and years[0].previous is not None  # October over October
    client.force_login(finance)
    page = client.get(reverse("reporting:summary"), {"year": "2026"})
    view = page.context["view"]
    assert page.status_code == 200 and "sv-chart-data" in page.content.decode()
    assert len(view["slots"]) == 12 and view["slots"][9].data.source == "system"  # October
    assert view["kpis"][2]["value"] == lines["200"].amount + september.values["net"]  # the year's net profit
    assert 'id="sv-month-10"' in page.content.decode()
    assert client.get(reverse("reporting:summary"), {"export": "xlsx"}).status_code == 200
    assert (
        client.post(reverse("reporting:summary"), {"file": SimpleUploadedFile("b.xlsx", data.getvalue())}).status_code
        == 302
    )


def test_the_summary_keeps_a_system_month(month, monkeypatch):
    """A system month is worked out once and kept: from its snapshot within the hour, again when older or asked to;
    a closed month for good, once closing has dropped the snapshot it had."""
    from django.utils import timezone

    from finance_saber.production.models import ClosedPeriod
    from finance_saber.reporting import stock_zone, summary
    from finance_saber.reporting.models import SummarySnapshot

    zone = stock_zone.Zone(OCT, OCT, stock_zone.Block(stock_zone.PRODUCTS, []), stock_zone.Block("materials", []))
    monkeypatch.setattr(stock_zone, "build", lambda *args, **kwargs: zone)
    calls = []
    real = summary.system_month
    monkeypatch.setattr(summary, "system_month", lambda month: calls.append(month) or real(month))
    first = summary.cached_month(OCT)
    assert calls == [OCT] and SummarySnapshot.objects.filter(month=OCT).exists()
    again = summary.cached_month(OCT)
    assert calls == [OCT] and again.values["net"] == first.values["net"]  # from the snapshot
    SummarySnapshot.objects.filter(month=OCT).update(built_at=timezone.now() - datetime.timedelta(hours=2))
    summary.cached_month(OCT)
    assert len(calls) == 2  # an hour old: worked out again
    summary.cached_month(OCT, refresh=True)
    assert len(calls) == 3
    ClosedPeriod.objects.create(closed_until=datetime.date(2026, 10, 31))
    SummarySnapshot.objects.filter(month=OCT).update(built_at=timezone.now() - datetime.timedelta(days=30))
    summary.cached_month(OCT, refresh=True)
    assert len(calls) == 3  # closed: kept for good


def test_the_comparison_skips_the_summary_figures(db):
    """«Свод» keeps its figures in the same table (section «svod»): the comparison does not show them."""
    from finance_saber.reporting import comparison, summary
    from finance_saber.reporting.models import ComparisonFigure

    sep = datetime.date(2026, 9, 1)
    ComparisonFigure.objects.create(month=sep, section="revenue", label="", value=D(900))
    ComparisonFigure.objects.create(month=sep, section=summary.SECTION, label="sales", value=D(5))
    report = comparison.build([sep])
    assert all(row.section != summary.SECTION for row in report.rows)
