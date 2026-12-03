"""The home page of finance and the director: the company on one screen, each figure a link to the page behind it.

* **Now**: money in the company's cash desks and bank (as the balance sheet's line 330 counts it: the desks in the
  financial turnover, in USD at today's rate), receivables and payables (lines 250 + 260 and 630 + 640, as «Обзор»
  shows them), the stock's value; the largest debtors and creditors of «Дт-Кт».
* **The month**: the chosen day's month as a whole (up to today while it runs) — sales (units, revenue with VAT —
  «Продажа») and production against their monthly plans, the money in and out of the cash desks and the bank; per
  product, plan against fact. Plans are monthly and production is often entered as the month's total (dated its
  last day), so a day within the month would show it at nothing.
* **The result of a month**: revenue, gross profit, expenses and net profit beside the month before, and a year's
  trend — the last month before the chosen day with figures (the one before it, else the latest with revenue). The
  page has one date, the day: the result follows it; a month of the trend opens its P&L.
* **Attention**: a month over but not closed, the balance sheet not balancing, figures not refreshed, the payroll
  not loaded, products sold without an excise rate, raw materials short, staff repaying loans never entered.

Speed: the balance sheet, the P&L and «Дт-Кт» are not worked out here — they are the daily snapshots
(reporting.DailyReport, refreshed hourly by the daily reports' timer) and, before the system, the workbook's
«Срав.таб»; a month's figures are read for the whole year in two queries. Only the month so far (sales, runs, the
cash desks) is worked out live.
"""

import datetime
from dataclasses import dataclass, field
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from finance_saber.core.memo import request_memo

from . import dashboard

ZERO = Decimal(0)
EXPENSE_CODES = ("50", "60", "70", "100", "160")  # selling, admin, other, financial, taxes (comparison.py)
TREND_MONTHS = 12
STALE = datetime.timedelta(hours=3)  # snapshots older than this are flagged


@dataclass
class Figure:
    label: str
    value: Decimal | None
    href: str = ""
    previous: Decimal | None = None
    unit: str = "$"  # "$", "UZS", "pcs"
    icon: str = "solar:chart-line-duotone"
    tone: str = "primary"
    note: str = ""
    good_when_up: bool = True
    parts: list = field(default_factory=list)  # (label, value, unit) under the figure
    plan_percent: int | None = None  # of the month's plan (the month so far)
    absolute: bool = False  # its change in dollars, not per cent (a profit that may cross zero)
    links: list = field(default_factory=list)  # (label, USD, url): parts with a page of their own

    @property
    def change(self) -> Decimal | None:
        if self.value is None or self.previous is None:
            return None
        return self.value - self.previous

    @property
    def change_percent(self) -> Decimal | None:
        """The change in per cent of the month before (None: no month before, or it was zero)."""
        if self.change is None or not self.previous:
            return None
        return self.change / abs(self.previous) * 100

    @property
    def good(self) -> bool:
        return (self.change or ZERO) >= 0 if self.good_when_up else (self.change or ZERO) <= 0


@dataclass
class Bar:
    """A month of the trend: revenue as a bar (height in % of the year's best), net profit as its dot."""

    month: datetime.date
    revenue: Decimal
    net: Decimal
    height: int
    source: str  # "system" | "workbook"
    current: bool = False


@dataclass
class Party:
    """A debtor or creditor of «Дт-Кт»: its row, what it owes or is owed in USD, its share of the total."""

    name: str
    usd: Decimal
    share: Decimal | None
    url: str


@dataclass
class Cockpit:
    today: datetime.date  # the day shown (today, or a day before it)
    rate: Decimal | None
    month: datetime.date  # the chosen day's month
    result_month: datetime.date  # the month whose result is shown
    result_note: str = ""  # why it isn't the previous month
    month_until: datetime.date | None = None  # the month's figures are up to this day: its end, or today
    as_of: datetime.datetime | None = None  # when the snapshot behind «now» was worked out
    now: list = field(default_factory=list)  # [Figure]
    sofar: list = field(default_factory=list)  # [Figure]
    result: list = field(default_factory=list)  # [Figure]
    margin: Decimal | None = None  # gross margin of the result month, %
    net_margin: Decimal | None = None
    trend: list = field(default_factory=list)  # [Bar]
    products: list = field(default_factory=list)  # the month so far, per product: plan and fact
    progress: int = 0  # how far through the month today is, %
    customers: list = field(default_factory=list)  # (name, USD, units, share %, url), the month so far
    debtors: list = field(default_factory=list)  # [Party]
    creditors: list = field(default_factory=list)  # [Party]
    parties_known: bool = False  # the snapshot keeps them (one worked out before they were kept doesn't)
    short_count: int = 0  # raw materials short
    attention: list = field(default_factory=list)  # (tone, text, url)
    is_today: bool = True

    @property
    def yesterday(self) -> datetime.date:
        return self.today - datetime.timedelta(days=1)

    @property
    def tomorrow(self) -> datetime.date | None:
        """The next day, while it isn't after today."""
        return None if self.is_today else self.today + datetime.timedelta(days=1)


def _previous(month: datetime.date) -> datetime.date:
    return (month - datetime.timedelta(days=1)).replace(day=1)


def _months_back(month: datetime.date, count: int) -> list[datetime.date]:
    months = [month]
    for _step in range(count - 1):
        months.insert(0, _previous(months[0]))
    return months


def _share(part, whole) -> Decimal | None:
    return part / whole * 100 if whole else None


def month_figures(months: list[datetime.date]) -> dict:
    """{month: {revenue, gross, expenses, net, source}} — each month's last daily snapshot, else the workbook's
    «Срав.таб»; months with neither are left out. Two queries for all of them."""
    from django.db.models import Max
    from django.db.models.functions import TruncMonth

    from finance_saber.reporting.models import ComparisonFigure, DailyReport

    first, last = min(months), max(months)
    end = (last.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)
    ends = (DailyReport.objects.filter(day__range=(first, end)).annotate(month=TruncMonth("day"))
            .values("month").annotate(last=Max("day")).values_list("last", flat=True))  # fmt: skip
    found = {}
    for report in DailyReport.objects.filter(day__in=list(ends)).only("day", "pnl"):
        if not report.pnl:
            continue
        pnl = {code: Decimal(value) for code, value in report.pnl.items()}
        found[report.day.replace(day=1)] = {
            "revenue": pnl.get("10", ZERO), "gross": pnl.get("30", ZERO), "net": pnl.get("200", ZERO),
            "expenses": sum((pnl.get(code, ZERO) for code in EXPENSE_CODES), ZERO), "source": "system",
        }  # fmt: skip
    book = {}
    for figure in ComparisonFigure.objects.filter(
        month__in=[month for month in months if month not in found],
        label="",
        section__in=("revenue", "gross", "net", "expenses"),
    ):
        book.setdefault(figure.month, {})[figure.section] = Decimal(figure.value or 0)  # fmt: skip
    for month, sections in book.items():
        found[month] = {key: sections.get(key, ZERO) for key in ("revenue", "gross", "net", "expenses")} | {
            "source": "workbook"
        }
    return found


def result_month(today: datetime.date, figures: dict) -> tuple[datetime.date, bool]:
    """The month whose result to show: the previous one when it has revenue, else the latest that has (a year
    back at most); and whether it was moved back."""
    previous = _previous(today.replace(day=1))
    for month in reversed(_months_back(previous, TREND_MONTHS)):
        if figures.get(month, {}).get("revenue"):
            return month, month != previous
    return previous, False


def build(user, day: datetime.date | None = None) -> Cockpit:
    """The page for ``day`` (today by default, never later): money, debts and stock at its end, its month (up to
    today while it runs), the result of the last month with figures before it."""
    from finance_saber.reporting import sales
    from finance_saber.reporting.models import DailyReport

    real = timezone.localdate()
    today = min(day, real) if day else real
    current = today.replace(day=1)
    previous = _previous(current)
    figures = month_figures(_months_back(previous, TREND_MONTHS + 1))
    chosen, moved = result_month(today, figures)
    rate = dashboard.exchange_rate(today)
    cockpit = Cockpit(today=today, rate=rate, month=current, result_month=chosen, is_today=today == real)
    if moved:
        cockpit.result_note = _("%(month)s has no figures yet: the latest month with them is shown.") % {
            "month": previous.strftime("%m.%Y")
        }
    latest = DailyReport.objects.filter(day__lte=today).order_by("-day").first()
    with request_memo():
        _now(cockpit, latest)
        month_end = (current.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)
        cockpit.month_until = until = min(month_end, real)
        _sofar(cockpit, rate, sales.build(current, until=until))
        _result(cockpit, chosen, figures)
        _attention(cockpit, user, latest)
    return cockpit


def _money(today: datetime.date) -> dict:
    """The company's money at the day's end, in USD at its rate — as the balance sheet's line 330 counts it (the
    cash desks in the financial turnover): {cash, card, bank, total}, and each one's cash book for the month up to
    the day (the balance sheet's own links: the БОН desk, its card, the bank)."""
    from finance_saber.reporting.balance_sheet import Figures, _link

    sheet = Figures(today)
    cash, card, bank = sheet.cash_desk(), sheet.card(), sheet.bank() + sheet.bank_currency()
    month = today.replace(day=1)
    return {"cash": cash, "card": card, "bank": bank, "total": cash + card + bank,
            "urls": {"cash": _link("340", month, today), "card": _link("380", month, today),
                     "bank": _link("360", month, today)}}  # fmt: skip


def _now(cockpit: Cockpit, latest):
    """Money at today's end; receivables, payables, stock and the largest debtors and creditors of the latest
    snapshot."""
    today = cockpit.today
    tag = f"?month={(latest.day if latest else today):%Y-%m}"
    money = _money(today)
    balance = {code: Decimal(value) for code, value in (latest.balance if latest else {}).items()}
    on = _("balance sheet at %(day)s") % {"day": latest.day.strftime("%d.%m.%Y")} if latest else ""
    stock = dashboard.stock(today)
    cockpit.short_count = stock["short_count"]
    cockpit.as_of = latest.built_at if latest else None
    receivable = balance.get("250", ZERO) + balance.get("260", ZERO) if balance else None
    payable = balance.get("630", ZERO) + balance.get("640", ZERO) if balance else None
    sheet = reverse("reporting:balance_sheet") + tag
    cockpit.now = [
        Figure(_("Money on the accounts"), money["total"], sheet, icon="solar:wallet-money-line-duotone",
               links=[(_("cash desks"), money["cash"], money["urls"]["cash"]),
                      (_("card"), money["card"], money["urls"]["card"]),
                      (_("bank"), money["bank"], money["urls"]["bank"])]),
        Figure(_("Receivables"), receivable, reverse("settlements:dtkt") + tag, icon="solar:hand-money-line-duotone",
               tone="success", note=on),
        Figure(_("Payables"), payable, reverse("settlements:dtkt") + tag, icon="solar:bill-list-line-duotone",
               tone="danger", good_when_up=False, note=on),
        Figure(_("Stock value"), balance.get("140") if balance else None, reverse("reporting:stock_zone") + tag,
               icon="solar:box-line-duotone", tone="warning",
               parts=[(_("finished goods"), stock["goods_units"], "pcs")]),
    ]  # fmt: skip
    parties = latest.parties if latest else {}
    cockpit.parties_known = bool(parties)

    def listed(key, total):
        rows = parties.get(key, [])
        return [Party(name, Decimal(usd), _share(Decimal(usd), total), reverse("settlements:dtkt_row", args=[pk]) + tag)
                for pk, name, usd in rows]  # fmt: skip

    cockpit.debtors = listed("debtors", receivable)
    cockpit.creditors = listed("creditors", payable)


def _sofar(cockpit: Cockpit, rate, sold):
    """The month as a whole (up to today while it runs): sales and production against their plans, money in and
    out."""
    today = cockpit.month_until
    tag = f"?month={cockpit.month:%Y-%m}"
    period = dashboard.Period(cockpit.month, today)
    plans = dashboard.products_month(period, show_sales=True, show_production=True)
    cockpit.progress = plans["month_progress"]
    rows = sorted(plans["rows"], key=lambda row: -(row["sales"]["plan"] or row["sales"]["fact"]))
    cockpit.products = rows[:8]
    totals = plans["totals"]
    flow = dashboard.cash_flow(period, rate)
    money_in, money_out = flow["totals"]["income"]["total"], flow["totals"]["expense"]["total"]
    total = sold.total
    selling, making = totals["sales"], totals["production"]
    cash = reverse("cashbook:operations", kwargs={"desk": "bon"}) + f"?date_from={cockpit.month}&date_to={today}"
    cockpit.sofar = [
        Figure(_("Sold"), Decimal(total.units), reverse("reporting:sales") + tag + "&by=products", unit="pcs",
               icon="solar:cart-large-minimalistic-line-duotone", plan_percent=selling["percent"],
               parts=[(_("plan"), selling["plan"], "pcs")]),
        Figure(_("Revenue with VAT"), total.usd, reverse("reporting:sales") + tag, icon="solar:graph-up-line-duotone",
               tone="success", parts=[(_("customers"), len(sold.organisations), "")]),
        Figure(_("Produced"), Decimal(making["fact"]), reverse("production:journal"), unit="pcs",
               icon="solar:bottle-line-duotone", tone="warning", plan_percent=making["percent"],
               parts=[(_("plan"), making["plan"], "pcs")]),
        Figure(_("Net cash flow"), money_in - money_out, cash, unit="UZS", icon="solar:transfer-vertical-line-duotone",
               tone="danger" if money_in < money_out else "info",
               parts=[(_("in"), money_in, "UZS"), (_("out"), money_out, "UZS")]),
    ]  # fmt: skip
    whole = total.usd or ZERO
    organisations = sorted(sold.organisations, key=lambda item: -(item.figures.usd or ZERO))[:5]
    cockpit.customers = [(item.short or item.label, item.figures.usd or ZERO, item.figures.units,
                          _share(item.figures.usd or ZERO, whole), reverse("reporting:sales") + tag)
                         for item in organisations]  # fmt: skip


def _result(cockpit: Cockpit, month: datetime.date, figures: dict):
    tag = f"?month={month:%Y-%m}"
    shown = figures.get(month) or {"revenue": None, "gross": None, "expenses": None, "net": None}
    before = figures.get(_previous(month)) or {}
    pnl = reverse("reporting:profit_and_loss") + tag
    cockpit.result = [
        Figure(_("Revenue"), shown["revenue"], pnl + "&open=10#line-10", before.get("revenue"),
               icon="solar:graph-up-line-duotone"),
        Figure(_("Gross profit"), shown["gross"], pnl + "&open=30#line-30", before.get("gross"),
               icon="solar:chart-2-line-duotone", tone="success"),
        Figure(_("Expenses from profit"), shown["expenses"], reverse("reporting:expenses") + tag,
               before.get("expenses"), icon="solar:bill-list-line-duotone", tone="warning", good_when_up=False),
        Figure(_("Net profit"), shown["net"], pnl, before.get("net"), icon="solar:wallet-money-line-duotone",
               tone="danger" if (shown["net"] or ZERO) < 0 else "info", absolute=True),
    ]  # fmt: skip
    if shown["revenue"]:
        cockpit.margin = _share(shown["gross"], shown["revenue"])
        cockpit.net_margin = _share(shown["net"], shown["revenue"])
    found = [(item, figures[item]) for item in _months_back(month, TREND_MONTHS) if item in figures]
    best = max((data["revenue"] for _item, data in found), default=ZERO) or Decimal(1)
    cockpit.trend = [Bar(item, data["revenue"], data["net"], max(int(data["revenue"] / best * 100), 2), data["source"],
                         item == month) for item, data in found]  # fmt: skip


def _attention(cockpit: Cockpit, user, latest):
    """What finance should look at, each with the page to do it on."""
    from finance_saber.payroll.models import PayrollMonth
    from finance_saber.production import excise, periods

    found = cockpit.attention
    previous = _previous(cockpit.month)
    sheet = reverse("reporting:balance_sheet")
    until = periods.closed_until()
    if until is None or until < previous:
        open_month = (until + datetime.timedelta(days=1)) if until else previous
        found.append(("info", _("%(month)s is over but not closed.") % {"month": open_month.strftime("%m.%Y")},
                      f"{sheet}?month={open_month:%Y-%m}"))  # fmt: skip
    if latest is None:
        found.append(("warning", _("No daily figures yet: the balance sheet and P&L are worked out hourly."), sheet))
    else:
        assets, liabilities = Decimal(latest.balance.get("430", "0")), Decimal(latest.balance.get("750", "0"))
        if abs(assets - liabilities) >= 1:
            found.append(("danger", _("The balance sheet doesn't balance: assets and liabilities differ by $ %(diff)s.")
                          % {"diff": f"{abs(assets - liabilities):,.0f}".replace(",", " ")},
                          f"{sheet}?month={latest.day:%Y-%m}"))  # fmt: skip
        if cockpit.is_today and timezone.now() - latest.built_at > STALE:  # a day gone by keeps its last figures
            found.append(("warning", _("The figures were last worked out %(when)s: the hourly refresh may be stopped.")
                          % {"when": timezone.localtime(latest.built_at).strftime("%d.%m %H:%M")},
                          f"{sheet}?month={latest.day:%Y-%m}"))  # fmt: skip
    if user.has_perm("payroll.view_payrollmonth") and not PayrollMonth.objects.filter(month=previous).exists():
        found.append(("warning", _("The payroll of %(month)s is not loaded.") % {"month": previous.strftime("%m.%Y")},
                      reverse("payroll:upload")))  # fmt: skip
    from finance_saber.planning import debts as region_debts

    closing = region_debts.shipped_while_closing(since=cockpit.month)
    if closing:
        found.append(("danger", _("%(count)s shipments this month went to regions that are closing.")
                      % {"count": len(closing)}, reverse("planning:collections")))  # fmt: skip
    unrated = excise.build(cockpit.month).unrated
    if unrated:
        found.append(("warning", _("%(count)s products sold this month have no excise rate.") % {"count": len(unrated)},
                      reverse("production:excise_rates")))  # fmt: skip
    if cockpit.short_count:
        found.append(("warning", _("%(count)s raw materials are short.") % {"count": cockpit.short_count},
                      reverse("production:materials")))  # fmt: skip
    if user.has_perm("payroll.view_payrollmonth"):
        from finance_saber.payroll import debts

        overpaid = [row for row in debts.month_view(previous) if row.status == "overpaid"]
        if overpaid:
            found.append(("info", _("%(count)s staff repay loans that were never entered.") % {"count": len(overpaid)},
                          reverse("payroll:debts") + f"?month={previous:%Y-%m}"))  # fmt: skip
