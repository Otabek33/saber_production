"""Plan against fact for days and periods: cash by article, collections by region.

The cash plan is a payment calendar: the company's money (the cash desks and the bank in the financial turnover, as
the balance sheet counts it) at each day's start and end — the real balance for days gone, projected from today's
by the plan for the days ahead — so a day the money would run out shows before it comes (a cash gap). Each article
and region has its plan against fact and the difference; a week's plan can be copied from the last one, or filled
with the average of the last four weeks' facts on the same weekday.
"""

import datetime
from collections import defaultdict
from decimal import Decimal

from django.db.models import F, Q, Sum

from finance_saber.cashbook.models import ACCOUNT_CURRENCY, Account, Article, ArticleKind, Kind, Operation, Region

from .models import CashPlan, CollectionPlan

ZERO = Decimal(0)
UZS_ACCOUNTS = [account for account in Account.values if ACCOUNT_CURRENCY[account] == "UZS"]


def week_of(date: datetime.date) -> list[datetime.date]:
    """Monday to Sunday of the week ``date`` falls in."""
    monday = date - datetime.timedelta(days=date.weekday())
    return [monday + datetime.timedelta(days=offset) for offset in range(7)]


def cash_operations(date_from, date_to):
    """Income and expense in the cash flow: the company's own desks and bank (the financial turnover, as the balance
    sheet counts money), not transfers, not bookkeeping articles, not cancelled."""
    return Operation.objects.posted().filter(
        date__gte=date_from,
        date__lte=date_to,
        kind__in=[Kind.INCOME, Kind.EXPENSE],
        category__article__in_cash_flow=True,
        desk__in_fin_turnover=True,
    )


def cash_fact(date_from, date_to, rate=None) -> dict:
    """{(article id, date): amount in UZS}; USD cash is converted at ``rate`` (skipped without one)."""
    totals = defaultdict(Decimal)
    rows = (
        cash_operations(date_from, date_to)
        .values("category__article_id", "date", "account")
        .annotate(total=Sum("amount"), total_uzs=Sum(F("amount") * F("rate")))
    )
    for row in rows:
        amount = row["total"]
        if ACCOUNT_CURRENCY[row["account"]] == "RUB":  # at each operation's own rate (UZS per RUB)
            amount = row["total_uzs"] or Decimal(0)
        elif ACCOUNT_CURRENCY[row["account"]] == "USD":
            if not rate:
                continue
            amount *= rate
        totals[(row["category__article_id"], row["date"])] += amount
    return totals


def cash_plan_grid(days: list[datetime.date], rate=None):
    """Rows of articles (income first) with plan and fact for each day, and day totals per kind.

    An article is listed when it is active, or has a plan or a movement in these days.
    """
    plans = {(p.article_id, p.date): p.amount for p in CashPlan.objects.filter(date__in=days)}
    facts = cash_fact(days[0], days[-1], rate)
    used = {article_id for article_id, _date in [*plans, *facts]}
    articles = Article.objects.filter(Q(is_active=True, in_cash_flow=True) | Q(pk__in=used)).exclude(
        kind=ArticleKind.TRANSFER
    )
    sections = {Kind.INCOME: [], Kind.EXPENSE: []}
    income_side = income_side_of_both()
    for article in articles.order_by("position", "name"):
        cells = [{"date": day, "plan": plans.get((article.pk, day)), "fact": facts.get((article.pk, day), ZERO)}
                 for day in days]  # fmt: skip
        row = {
            "article": article,
            "cells": cells,
            "plan": sum((cell["plan"] or ZERO for cell in cells), ZERO),
            "fact": sum((cell["fact"] for cell in cells), ZERO),
        }
        if article.kind == ArticleKind.INCOME or (article.kind == ArticleKind.BOTH and income_side.get(article.pk)):
            sections[Kind.INCOME].append(row)
        else:
            sections[Kind.EXPENSE].append(row)
    totals = {
        kind: {
            "days": [
                {
                    "plan": sum((row["cells"][i]["plan"] or ZERO for row in rows), ZERO),
                    "fact": sum((row["cells"][i]["fact"] for row in rows), ZERO),
                }
                for i in range(len(days))
            ],
            "plan": sum((row["plan"] for row in rows), ZERO),
            "fact": sum((row["fact"] for row in rows), ZERO),
        }
        for kind, rows in sections.items()
    }
    return sections, totals


def income_side_of_both() -> dict[int, bool]:
    """{article id: True} for income-or-expense articles mostly used for money coming in.

    E.g. "Месный продажа" is income with the odd refund; "Местные поставщики" the reverse.
    """
    totals = defaultdict(lambda: {Kind.INCOME: ZERO, Kind.EXPENSE: ZERO})
    rows = (
        Operation.objects.posted()
        .filter(category__article__kind=ArticleKind.BOTH, kind__in=[Kind.INCOME, Kind.EXPENSE])
        .values("category__article_id", "kind")
        .annotate(total=Sum("amount"))
    )
    for row in rows:
        totals[row["category__article_id"]][row["kind"]] = row["total"]
    return {article_id: sides[Kind.INCOME] >= sides[Kind.EXPENSE] for article_id, sides in totals.items()}


def save_cash_plan(data, days, user=None) -> int:
    """Write edited cells named plan-<article id>-<yyyy-mm-dd>; an empty cell removes the plan."""
    return _save_grid(data, days, CashPlan, "article", user)


def collections_fact(date_from, date_to) -> dict:
    """{(region id, date): received}: bank income from counterparties, each credited to the region its payer was in
    on the day it paid (cashbook/regions.py) — so moving a counterparty doesn't move what it paid before."""
    from finance_saber.cashbook import regions

    rows = list(
        Operation.objects.posted()
        .filter(
            date__gte=date_from,
            date__lte=date_to,
            kind=Kind.INCOME,
            account__in=UZS_ACCOUNTS,
            counterparty__isnull=False,
            category__article__in_cash_flow=True,
        )
        .values("counterparty_id", "counterparty__region_id", "date")
        .annotate(total=Sum("amount"))
    )
    history = regions.region_history({row["counterparty_id"] for row in rows})
    found = defaultdict(Decimal)
    for row in rows:
        region_id = regions.region_at(history, row["counterparty_id"], row["date"], row["counterparty__region_id"])
        if region_id is not None:
            found[(region_id, row["date"])] += row["total"]
    return dict(found)


def collection_grid(days: list[datetime.date]):
    """Each region's plan and fact per day; its manager the one in charge when the week began."""
    from finance_saber.cashbook import regions

    plans = {(p.region_id, p.date): p.amount for p in CollectionPlan.objects.filter(date__in=days)}
    facts = collections_fact(days[0], days[-1])
    used = {region_id for region_id, _date in [*plans, *facts]}
    managers = regions.manager_history()
    rows = []
    for region in Region.objects.filter(Q(is_active=True) | Q(pk__in=used)).order_by("manager", "name"):
        if region.status_on(days[0]) == "closed" and region.pk not in used:
            continue  # wound down and paid off: out of the plan
        cells = [{"date": day, "plan": plans.get((region.pk, day)), "fact": facts.get((region.pk, day), ZERO)}
                 for day in days]  # fmt: skip
        plan = sum((cell["plan"] or ZERO for cell in cells), ZERO)
        fact = sum((cell["fact"] for cell in cells), ZERO)
        rows.append({"region": region, "manager": regions.manager_at(managers, region, days[0]), "cells": cells,
                     "plan": plan, "fact": fact, "percent": percent(fact, plan),
                     "status": region.status_on(days[0])})  # fmt: skip
    rows.sort(key=lambda row: (row["manager"] or "~", row["region"].name))
    totals = [
        {
            "plan": sum((row["cells"][i]["plan"] or ZERO for row in rows), ZERO),
            "fact": sum((row["cells"][i]["fact"] for row in rows), ZERO),
        }
        for i in range(len(days))
    ]
    return rows, totals


def save_collection_plan(data, days, user=None) -> int:
    return _save_grid(data, days, CollectionPlan, "region", user)


def _save_grid(data, days, model, field, user) -> int:
    existing = {(getattr(p, f"{field}_id"), p.date): p for p in model.objects.filter(date__in=days)}
    allowed_days = {day.isoformat(): day for day in days}
    changed = 0
    for name, value in data.items():
        parts = name.split("-", 2)
        if len(parts) != 3 or parts[0] != "plan" or not parts[1].isdigit() or parts[2] not in allowed_days:
            continue
        key = (int(parts[1]), allowed_days[parts[2]])
        amount = parse_amount(value)
        current = existing.get(key)
        if amount is None:  # emptied: no plan for that day
            if current:
                current.delete()
                changed += 1
            continue
        if current is None:
            model.objects.create(**{f"{field}_id": key[0]}, date=key[1], amount=amount, updated_by=user)
            changed += 1
        elif current.amount != amount:
            current.amount, current.updated_by = amount, user
            current.save(update_fields=["amount", "updated_by", "updated_at"])
            changed += 1
    return changed


def parse_amount(value) -> Decimal | None:
    """ "1 250 000" or "1250000,50" → Decimal; empty → None; invalid or negative → None."""
    text = str(value or "").replace("\xa0", "").replace(" ", "").replace(",", ".")
    if not text:
        return None
    try:
        amount = Decimal(text)
    except ArithmeticError:
        return None
    return amount if amount >= 0 else None


def percent(fact, plan):
    return round(fact * 100 / plan) if plan else None


# --- The payment calendar: money at each day's start and end -----------------------------------------------------


def money_on(day: datetime.date, rate) -> Decimal:
    """The company's money at ``day``'s end in UZS: the desks in the financial turnover, USD at ``rate``, roubles at
    their operations' own rates (as the plan's fact counts them)."""
    from finance_saber.cashbook.ledger import balances

    total = ZERO
    for account, amount in balances(Operation.objects.posted().filter(desk__in_fin_turnover=True,
                                                                      date__lte=day)).items():  # fmt: skip
        currency = ACCOUNT_CURRENCY.get(account, "UZS")
        if currency == "UZS":
            total += amount
        elif currency == "USD" and rate:
            total += amount * rate
    return total


def calendar(days: list[datetime.date], totals: dict, rate, today: datetime.date) -> dict:
    """The week's money day by day: {"days": [{date, opening, money_in, money_out, closing, actual}], "gap": the first
    day the projected balance falls below zero (or None), "closing": the week's end}.

    Days up to today: the real balances and the cash book's money in and out. Days after: from the last real balance
    by the plan (a day after today in a later week starts from today's balance plus the plan between).
    """
    from django.db.models import Sum

    first = days[0]
    eve = first - datetime.timedelta(days=1)
    if eve <= today:
        balance = money_on(min(eve, today), rate)
    else:  # a week ahead: today's money plus what is planned from tomorrow until the week starts
        plans = CashPlan.objects.filter(date__gt=today, date__lt=first).values("article__kind", "article_id").annotate(
            total=Sum("amount"))  # fmt: skip
        income_side = income_side_of_both()
        balance = money_on(today, rate)
        for plan in plans:
            income = plan["article__kind"] == ArticleKind.INCOME or (
                plan["article__kind"] == ArticleKind.BOTH and income_side.get(plan["article_id"])
            )
            balance += plan["total"] if income else -plan["total"]
    found, gap = [], None
    for index, day in enumerate(days):
        income, expense = totals["income"]["days"][index], totals["expense"]["days"][index]
        actual = day <= today
        money_in = income["fact"] if actual else income["plan"]
        money_out = expense["fact"] if actual else expense["plan"]
        opening = balance
        balance = money_on(day, rate) if actual else balance + money_in - money_out
        # What moved the money but isn't money in or out of the plan: transfers between desks, «Фин оборот» and
        # other transfer articles, conversions — so opening + in − out + other = closing, always.
        other = balance - opening - money_in + money_out if actual else ZERO
        found.append({"date": day, "opening": opening, "money_in": money_in, "money_out": money_out,
                      "other": other, "closing": balance, "actual": actual,
                      "plan_in": income["plan"], "plan_out": expense["plan"]})  # fmt: skip
        if not actual and balance < 0 and gap is None:
            gap = found[-1]
    return {"days": found, "gap": gap, "closing": balance, "opening": found[0]["opening"] if found else ZERO}


def variance(row) -> dict:
    """A row's week: fact less plan, and the fact as a share of the plan (%)."""
    return {"difference": row["fact"] - row["plan"], "percent": percent(row["fact"], row["plan"])}


# --- Filling a week: the last week's plan, or the last four weeks' average -----------------------------------------


def copy_week(model, field: str, days: list[datetime.date], user=None) -> int:
    """The previous week's plan into this week's empty cells, day for day. Returns the cells filled."""
    taken = set(model.objects.filter(date__in=days).values_list(f"{field}_id", "date"))
    created = []
    for plan in model.objects.filter(date__in=[day - datetime.timedelta(days=7) for day in days]):
        key = (getattr(plan, f"{field}_id"), plan.date + datetime.timedelta(days=7))
        if key not in taken:
            created.append(model(**{f"{field}_id": key[0]}, date=key[1], amount=plan.amount, updated_by=user))
    model.objects.bulk_create(created)
    return len(created)


def average_week(model, field: str, days: list[datetime.date], facts, user=None) -> int:
    """This week's empty cells filled with the average fact of the same weekday over the last four weeks (``facts``:
    (date_from, date_to) → {(key, date): amount}). Returns the cells filled."""
    start = days[0] - datetime.timedelta(days=28)
    history = facts(start, days[0] - datetime.timedelta(days=1))
    sums = defaultdict(Decimal)
    for (key, day), amount in history.items():
        if amount > 0:
            sums[(key, day.weekday())] += amount
    taken = set(model.objects.filter(date__in=days).values_list(f"{field}_id", "date"))
    created = []
    for (key, weekday), total in sums.items():
        day = days[weekday]
        if (key, day) not in taken and (amount := (total / 4).quantize(Decimal(1))) > 0:
            created.append(model(**{f"{field}_id": key}, date=day, amount=amount, updated_by=user))
    model.objects.bulk_create(created)
    return len(created)


# --- Excel ---------------------------------------------------------------------------------------------------------


def grid_sheet(title: str, first: str, rows, days, label, extra=None):
    """A plan grid as a sheet: each row's plan and fact per day, the week's plan, fact and difference."""
    from django.utils.translation import gettext as _

    from finance_saber.cashbook import exports

    headers = [first, *(extra or [])]
    for day in days:
        headers += [f"{day:%d.%m} {_('plan')}", f"{day:%d.%m} {_('fact')}"]
    headers += [_("Week: plan"), _("Week: fact"), _("Difference")]
    data = []
    for row in rows:
        line = [label(row), *([row["manager"]] if extra else [])]
        for cell in row["cells"]:
            line += [cell["plan"], cell["fact"] or None]
        line += [row["plan"], row["fact"], row["fact"] - row["plan"]]
        data.append(line)
    start = len(extra or []) + 1
    return exports.Sheet(title, headers, data, money_columns=range(start, len(headers)))
