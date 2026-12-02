"""The home page of finance and the director (core/cockpit.py): now, the month so far, a month's result, attention."""

import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.urls import reverse

from finance_saber.core import cockpit
from finance_saber.reporting.models import DailyReport
from finance_saber.settlements.models import DtKtRow, Section

D = Decimal
TODAY = datetime.date(2026, 12, 2)


@pytest.fixture
def today(monkeypatch):
    from django.utils import timezone

    stub = SimpleNamespace(localdate=lambda: TODAY, now=timezone.now, localtime=timezone.localtime)
    monkeypatch.setattr(cockpit, "timezone", stub)
    return TODAY


def snapshot(day, revenue, gross, net, parties=None, **balance):
    pnl = {"10": str(revenue), "30": str(gross), "200": str(net), "60": "100", "50": "20"}
    return DailyReport.objects.create(day=day, pnl=pnl, balance={code: str(value) for code, value in balance.items()},
                                      parties=parties or {})  # fmt: skip


def test_the_result_is_the_previous_month_beside_the_one_before(db, today, superuser):
    snapshot(datetime.date(2026, 10, 31), 1000, 400, 50)
    row = DtKtRow.objects.create(section=Section.GROUP, name="Simba")
    parties = {"debtors": [[row.pk, "Simba", "60"]], "creditors": [[row.pk, "Simba", "40"]]}
    snapshot(datetime.date(2026, 11, 30), 1200, 500, -30, parties,
             **{"250": 70, "260": 30, "630": 40, "430": 900, "750": 900})  # fmt: skip
    found = cockpit.build(superuser)
    assert found.result_month == datetime.date(2026, 11, 1) and not found.result_note
    revenue, gross, expenses, net = found.result
    assert revenue.value == 1200 and revenue.previous == 1000 and round(revenue.change_percent) == 20
    assert expenses.value == 120 and not expenses.good_when_up
    assert net.absolute and net.change == -80 and not net.good
    assert round(found.margin, 1) == D("41.7")
    assert [bar.month for bar in found.trend] == [datetime.date(2026, 10, 1), datetime.date(2026, 11, 1)]
    assert found.trend[-1].current and found.trend[-1].height == 100
    owed = found.now[1]
    assert owed.value == 100 and owed.href.startswith(reverse("settlements:dtkt"))  # receivables 250 + 260
    assert found.now[2].value == 40  # payables 630 + 640
    debtor = found.debtors[0]
    assert debtor.usd == 60 and debtor.share == 60
    assert debtor.url.startswith(reverse("settlements:dtkt_row", args=[row.pk]))
    assert found.creditors[0].share == 100 and found.parties_known
    assert not any(tone == "danger" for tone, _text, _url in found.attention)  # the sheet balances


def test_a_month_without_figures_gives_way_to_the_latest_with_them(db, today, superuser):
    snapshot(datetime.date(2026, 10, 31), 1000, 400, 50)
    snapshot(datetime.date(2026, 11, 30), 0, 0, 0, **{"430": 900, "750": 800})  # November not counted yet
    found = cockpit.build(superuser)
    assert found.result_month == datetime.date(2026, 10, 1) and "11.2026" in found.result_note
    assert not found.parties_known  # November's snapshot keeps no debtors: not «nobody owes us»
    assert cockpit.build(superuser, datetime.date(2026, 12, 1)).result_month == datetime.date(2026, 10, 1)  # same
    assert any(tone == "danger" and "100" in text for tone, text, _url in found.attention)  # the latest sheet is off


def test_who_gets_which_home(client, finance, planner, today):
    client.force_login(finance)
    page = client.get(reverse("core:home"))
    assert page.status_code == 200 and "cockpit" in page.context and "money" not in page.context
    cash = client.get(reverse("core:home"), {"view": "cash"})
    assert "cockpit" not in cash.context and "money" in cash.context  # the cash dashboard, by «Денежный вид»
    assert "cockpit" not in client.get(reverse("core:home"), {"period": "week"}).context
    client.force_login(planner)
    assert "cockpit" not in client.get(reverse("core:home")).context


def test_money_is_counted_as_the_balance_sheet(db, today, superuser, monkeypatch):
    """Only the desks in the financial turnover, in USD at today's rate (line 330), not every desk."""
    from finance_saber.reporting import balance_sheet

    monkeypatch.setattr(balance_sheet.Figures, "cash", lambda self: {"cash_uzs": D(10), "card": D(5), "bank": D(100),
                                                                     "bank_usd": D(1)})  # fmt: skip
    money = cockpit.build(superuser).now[0]
    assert money.value == 116 and [value for _label, value, _url in money.links] == [10, 5, 101]


def test_the_daily_snapshot_keeps_the_largest_debtors_and_creditors(db, monkeypatch):
    from finance_saber.reporting import balance_sheet, daily

    row = DtKtRow.objects.create(section=Section.GROUP, name="Simba")
    lines = [SimpleNamespace(row=row, counted=True, closing=D("12.5")), SimpleNamespace(row=row, counted=False,
                                                                                         closing=D(99))]  # fmt: skip
    monkeypatch.setattr(balance_sheet, "dtkt_lines", lambda day: lines)
    monkeypatch.setattr(balance_sheet, "compute", lambda day: {})
    report = daily.build(datetime.date(2026, 11, 30))
    assert report.parties == {"debtors": [[row.pk, "Simba", "12.50"]], "creditors": []}


def test_a_day_before_today(db, today, superuser, client, finance):
    """A chosen day: never after today; the month so far is its month up to it; the result defaults to the month
    before it; the money opens each cash book for the month up to the day."""
    found = cockpit.build(superuser, day=datetime.date(2026, 10, 15))
    assert found.today == datetime.date(2026, 10, 15) and not found.is_today and found.tomorrow.day == 16
    assert found.month == datetime.date(2026, 10, 1) and found.result_month == datetime.date(2026, 9, 1)
    assert found.month_until == datetime.date(2026, 10, 31) and found.progress == 100  # the month as a whole
    assert cockpit.build(superuser).month_until == TODAY  # the running month: up to today
    cash, card, bank = (url for _label, _usd, url in found.now[0].links)
    assert cash == reverse("cashbook:operations", kwargs={"desk": "bon"}) + "?date_from=2026-10-01&date_to=2026-10-15"
    assert card.endswith("&account=card") and bank.startswith(reverse("cashbook:operations", kwargs={"desk": "bank"}))
    later = cockpit.build(superuser, day=datetime.date(2027, 1, 5))
    assert later.today == TODAY and later.is_today and later.tomorrow is None
    client.force_login(finance)
    page = client.get(reverse("core:home"), {"day": "2026-10-15", "month": "2026-08"})  # one date: the day
    assert page.context["cockpit"].result_month == datetime.date(2026, 9, 1)
    content = page.content.decode()
    assert "month=2026-07" not in content and f'href="{reverse("reporting:profit_and_loss")}?month=' in content
    assert client.get(reverse("core:home"), {"day": "2026-02-31"}).status_code == 200  # no such day: today


def test_sales_up_to_a_day(db):
    """«Продажа» with ``until`` counts the shipments up to that day only."""
    from finance_saber.cashbook.models import Company
    from finance_saber.production.models import Product, ProductShipment, ProductShipmentLine
    from finance_saber.reporting import sales

    product = Product.objects.create(name="Juice", volume=D("0.45"))
    customer = Company.objects.create(name="Shop")
    for day, quantity in ((5, 10), (20, 7)):
        shipment = ProductShipment.objects.create(date=datetime.date(2026, 10, day), customer=customer)
        ProductShipmentLine.objects.create(shipment=shipment, product=product, quantity=quantity, amount=D(1000))
    month = datetime.date(2026, 10, 1)
    assert sales.build(month).total.units == 17
    assert sales.build(month, until=datetime.date(2026, 10, 10)).total.units == 10
