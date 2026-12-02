"""The balance sheet and the P&L, worked out automatically every day: ``build_due`` (run by the daily reports'
timer every 5 minutes on the server, and by telegram_poll locally) refreshes today's figures once an hour and
finishes yesterday's after midnight. Each day keeps its last figures (DailyReport), so the pages show how the
month went day by day. A closed month's days are not worked out again: its figures stay as they were closed.
"""

import datetime
from decimal import Decimal

from django.utils import timezone

REFRESH = datetime.timedelta(hours=1)
CENT = Decimal("0.01")


def build(day: datetime.date):
    """Work out and keep ``day``'s balance sheet (at its end), its month's P&L up to it and the largest debtors and
    creditors."""
    from finance_saber.core.memo import request_memo

    from . import balance_sheet, pnl
    from .models import DailyReport

    with request_memo():
        balance = balance_sheet.compute(day)
        statement = pnl.build(day.replace(day=1), with_previous=False)
        parties = balance_sheet.parties(day)  # the same «Дт-Кт» rows the sheet just counted
    report, _created = DailyReport.objects.update_or_create(day=day, defaults={
        "balance": {code: str(value.quantize(CENT)) for code, value in balance.items()},
        "pnl": {line.code: str(line.amount.quantize(CENT)) for line in statement.lines},
        "parties": parties,
    })  # fmt: skip
    return report


def build_due(now: datetime.datetime | None = None) -> list[datetime.date]:
    """Refresh today's figures when an hour old (or missing), and yesterday's when not worked out after it ended.
    Returns the days worked out."""
    from finance_saber.production import periods

    from .models import DailyReport

    now = now or timezone.now()
    today = timezone.localdate(now)
    yesterday = today - datetime.timedelta(days=1)
    kept = {report.day: report.built_at for report in DailyReport.objects.filter(day__in=(today, yesterday))}
    due = []
    yesterday_ended = timezone.make_aware(datetime.datetime.combine(today, datetime.time.min))
    if yesterday not in kept or kept[yesterday] < yesterday_ended:
        due.append(yesterday)
    if today not in kept or now - kept[today] >= REFRESH:
        due.append(today)
    until = periods.closed_until()
    due = [day for day in due if not periods.is_closed(day, until)]
    for day in due:
        build(day)
    if due:  # «Свод» of the month worked out ahead, so its page opens at once
        from . import summary

        summary.warm(due[-1])
    return due


def month_history(month: datetime.date) -> list:
    """The month's days with figures, newest first, each with what changed from the day before it."""
    from .expenses import month_span
    from .models import DailyReport

    start, end = month_span(month)
    reports = list(DailyReport.objects.filter(day__range=(start, end)).order_by("day"))
    rows, before = [], None
    for report in reports:
        figures = {
            "assets": Decimal(report.balance.get("430", "0")), "owed": Decimal(report.balance.get("650", "0")),
            "revenue": Decimal(report.pnl.get("10", "0")), "profit": Decimal(report.pnl.get("200", "0")),
        }  # fmt: skip
        change = {key: value - before[key] for key, value in figures.items()} if before else {}
        rows.append({"day": report.day, "built_at": report.built_at, **figures, "change": change})
        before = figures
    return rows[::-1]
