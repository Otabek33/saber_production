import datetime

from django.contrib import messages
from django.core.paginator import Paginator
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext_lazy as _

from finance_saber.cashbook.models import ExchangeRate
from finance_saber.core.permissions import permission

from . import services
from .forms import ExchangeRateForm

PLAN_EDIT = ("add", "change", "delete")


def selected_week(request) -> list[datetime.date]:
    return services.week_of(parse_date(request.GET.get("date") or "") or timezone.localdate())


def week_context(request, days):
    return {
        "days": days,
        "today": timezone.localdate(),
        "previous_week": days[0] - datetime.timedelta(days=7),
        "next_week": days[0] + datetime.timedelta(days=7),
        "editing": "edit" in request.GET,
    }


def _fill(request, model, field, days, facts, url) -> bool:
    """«Copy last week» / «4-week average» into the week's empty cells; True when the request was one of them."""
    action = request.POST.get("fill")
    if action not in ("copy", "average"):
        return False
    if action == "copy":
        count = services.copy_week(model, field, days, user=request.user)
    else:
        count = services.average_week(model, field, days, facts, user=request.user)
    if count:
        messages.success(request, _("Plan filled: %(count)s cells (only empty ones).") % {"count": count})
    else:
        messages.info(request, _("Nothing to fill: the cells are taken or there is nothing to take."))
    return True


@permission(view="planning.view_cashplan", change=tuple(f"planning.{a}_cashplan" for a in PLAN_EDIT))
def cash_plan(request):
    """The week's payment calendar: planned money in and out by article next to the cash book, the money at each day's
    start and end (real for days gone, projected for the days ahead) and the day it would run out."""
    days = selected_week(request)
    here = f"{reverse('planning:cash')}?date={days[0].isoformat()}"
    rate = ExchangeRate.on(min(days[-1], timezone.localdate()))
    if request.method == "POST":
        changed = services.save_cash_plan(request.POST, days, user=request.user)  # typed cells first, then a fill
        if not _fill(request, services.CashPlan, "article", days, lambda a, b: services.cash_fact(a, b, rate), here):
            messages.success(request, _("Plan saved (%(count)s figures changed).") % {"count": changed})
        return redirect(here)
    sections, totals = services.cash_plan_grid(days, rate=rate)
    for row in [*sections["income"], *sections["expense"]]:
        row.update(services.variance(row))
    if request.GET.get("export") == "xlsx":
        from finance_saber.cashbook import exports

        sheets = [services.grid_sheet(str(title), str(_("Article")), sections[kind], days,
                                      lambda row: row["article"].name)
                  for kind, title in (("income", _("Money in")), ("expense", _("Money out")))]  # fmt: skip
        return exports.xlsx_response(f"{_('Cash plan')} {days[0]:%d.%m.%Y}.xlsx", sheets)
    net = [
        {"plan": income["plan"] - expense["plan"], "fact": income["fact"] - expense["fact"]}
        for income, expense in zip(totals["income"]["days"], totals["expense"]["days"], strict=True)
    ]
    today = timezone.localdate()
    money = services.calendar(days, totals, rate, today)
    return render(
        request,
        "planning/cash_plan.html",
        {
            **week_context(request, days),
            "income_rows": sections["income"],
            "expense_rows": sections["expense"],
            "totals": totals,
            "net": net,
            "rate": rate,
            "money": money,
            "execution_in": services.percent(totals["income"]["fact"], totals["income"]["plan"]),
            "execution_out": services.percent(totals["expense"]["fact"], totals["expense"]["plan"]),
            "export_url": f"?date={days[0].isoformat()}&export=xlsx",
        },
    )


@permission(view="planning.view_collectionplan", change=tuple(f"planning.{a}_collectionplan" for a in PLAN_EDIT))
def collection_plan(request):
    """The week's planned collections by sales region next to bank receipts from each, by manager: what is left to
    collect, each region's and manager's execution."""
    days = selected_week(request)
    here = f"{reverse('planning:collections')}?date={days[0].isoformat()}"
    if request.method == "POST":
        changed = services.save_collection_plan(request.POST, days, user=request.user)  # typed cells first
        if not _fill(request, services.CollectionPlan, "region", days, services.collections_fact, here):
            messages.success(request, _("Plan saved (%(count)s figures changed).") % {"count": changed})
        return redirect(here)
    from . import debts

    rows, totals = services.collection_grid(days)
    owed, nowhere = debts.by_region(min(days[-1], timezone.localdate()))
    for row in rows:
        row.update(services.variance(row))
        row["debt"] = owed[row["region"].pk].debt if row["region"].pk in owed else services.ZERO
    winding = [owed.get(row["region"].pk) or debts.RegionDebt(row["region"]) for row in rows
               if row["status"] != "open"]  # fmt: skip
    if request.GET.get("export") == "xlsx":
        from finance_saber.cashbook import exports

        sheet = services.grid_sheet(str(_("Collections")), str(_("Region")), rows, days, lambda row: row["region"].name,
                                    extra=[str(_("Manager"))])  # fmt: skip
        return exports.xlsx_response(f"{_('Collections')} {days[0]:%d.%m.%Y}.xlsx", [sheet])
    plan_total = sum((row["plan"] for row in rows), services.ZERO)
    fact_total = sum((row["fact"] for row in rows), services.ZERO)
    managers = {}
    for row in rows:
        group = managers.setdefault(row["manager"] or "", {"plan": services.ZERO, "fact": services.ZERO,
                                                                  "regions": 0})  # fmt: skip
        group["plan"] += row["plan"]
        group["fact"] += row["fact"]
        group["regions"] += 1
    by_manager = [{"name": name, **group, "percent": services.percent(group["fact"], group["plan"])}
                  for name, group in sorted(managers.items(), key=lambda item: -item[1]["plan"])]  # fmt: skip
    today = timezone.localdate()
    return render(
        request,
        "planning/collection_plan.html",
        {
            **week_context(request, days),
            "rows": rows,
            "totals": totals,
            "plan_total": plan_total,
            "fact_total": fact_total,
            "left": max(plan_total - fact_total, services.ZERO),
            "percent_total": services.percent(fact_total, plan_total),
            "by_manager": by_manager,
            "progress": round(sum(1 for day in days if day <= today) * 100 / 7),
            "debt_total": sum((row["debt"] for row in rows), services.ZERO),
            "owed_total": sum((row["debt"] for row in rows), services.ZERO)
            + sum((f.debt for f in nowhere), services.ZERO),
            "winding": winding,
            "nowhere": nowhere,
            "nowhere_total": sum((firm.debt for firm in nowhere), services.ZERO),
            "shipped_closing": debts.shipped_while_closing(since=today - datetime.timedelta(days=90)),
            "export_url": f"?date={days[0].isoformat()}&export=xlsx",
        },
    )


@permission(view="cashbook.view_exchangerate", change="cashbook.add_exchangerate")
def exchange_rates(request):
    """USD rates by date: add the day's rate; the latest one on or before a date applies to it."""
    form = ExchangeRateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        rate, created = ExchangeRate.objects.update_or_create(
            date=form.cleaned_data["date"], defaults={"rate": form.cleaned_data["rate"]}
        )
        messages.success(request, _("Rate saved.") if created else _("Rate updated."))
        return redirect("planning:rates")
    page = Paginator(ExchangeRate.objects.all(), 20).get_page(request.GET.get("page"))
    return render(request, "planning/exchange_rates.html", {"form": form, "page_obj": page})
