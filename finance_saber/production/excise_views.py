"""Excise pages: the handbook of excise groups and their rates per litre (which product is in which group), and the
month's excise on sales worked out from them (excise.py) — what the «Дт-Кт» «Акциз» row is credited with."""

import datetime

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from finance_saber.core.memo import request_memo
from finance_saber.core.permissions import permission

from . import excise, periods
from . import forms as forms_module
from .models import ExciseGroup, ExciseRate, Product, ProductShipmentLine

VIEW = ("production.view_excisegroup", "production.view_exciserate")
CHANGE = ("production.add_exciserate", "production.change_exciserate", "production.change_excisegroup")


def _closed_sales(product: Product) -> bool:
    """Whether a closed month has sales of the product: its group then can't change (it would rewrite that month)."""
    until = periods.closed_until()
    if until is None:
        return False
    return ProductShipmentLine.objects.filter(product=product, shipment__date__lte=until).exists()


@permission(view=VIEW, change=CHANGE)
def rates_page(request):
    """«Акциз» (Handbooks): the groups with their rate in force and its history, a rate added from a month, and the
    products of each group."""
    editing = None
    if request.GET.get("edit", "").isdigit():
        editing = get_object_or_404(ExciseRate, pk=request.GET["edit"])
    group = None
    if request.GET.get("group", "").isdigit():
        group = get_object_or_404(ExciseGroup, pk=request.GET["group"])
    action = request.POST.get("action") if request.method == "POST" else ""
    rate_form = forms_module.ExciseRateForm(request.POST if action == "rate" else None, instance=editing,
                                            prefix="rate")  # fmt: skip
    group_form = forms_module.ExciseGroupForm(request.POST if action == "group" else None, instance=group,
                                              prefix="group")  # fmt: skip
    if action == "rate" and rate_form.is_valid():
        rate = rate_form.save(commit=False)
        if not rate.pk:
            rate.created_by = request.user
        rate.save()
        messages.success(request, _("Rate saved."))
        return redirect("production:excise_rates")
    if action == "group" and group_form.is_valid():
        group_form.save()
        messages.success(request, _("Group saved."))
        return redirect("production:excise_rates")
    if action == "assign":
        return _assign(request)
    month = timezone.localdate().replace(day=1)
    groups = []
    for item in ExciseGroup.objects.prefetch_related("rates", "products"):
        rates = list(item.rates.all())
        current = next((rate for rate in rates if rate.date <= month), None)
        for rate in rates:
            rate.in_force = rate is current
            rate.ahead = rate.date > month
        groups.append({"group": item, "current": current, "rates": rates,
                       "products": [product for product in item.products.all() if product.is_active]})  # fmt: skip
    products = Product.objects.filter(is_active=True).select_related("excise_group").order_by("position", "name")
    return render(request, "production/excise_rates.html", {
        "groups": groups, "products": products, "all_groups": ExciseGroup.objects.all(),
        "rate_form": rate_form, "group_form": group_form, "editing": editing, "editing_group": group,
        "can_edit": request.user.has_perms(CHANGE), "month": month,
    })  # fmt: skip


def _assign(request):
    """Each product's group from the page's selects: a change is refused while a closed month has its sales."""
    groups = {str(group.pk): group for group in ExciseGroup.objects.all()}
    changed, refused = 0, []
    with transaction.atomic():
        for product in Product.objects.filter(is_active=True).select_related("excise_group"):
            name = f"product-{product.pk}"
            if name not in request.POST:
                continue
            chosen = groups.get(request.POST[name])
            if (chosen.pk if chosen else None) == product.excise_group_id:
                continue
            if _closed_sales(product):
                refused.append(product.name)
                continue
            product.excise_group = chosen
            product.save(update_fields=["excise_group"])
            changed += 1
    if changed:
        messages.success(request, _("Products' excise groups saved: %(count)s.") % {"count": changed})
    if refused:
        messages.error(request, _("Not changed, a closed month has their sales (reopen it first): %(names)s.")
                       % {"names": ", ".join(refused)})  # fmt: skip
    return redirect(f"{reverse('production:excise_rates')}#products")


@require_POST
@permission(view=VIEW, change="production.delete_exciserate")
def rate_delete(request, pk):
    get_object_or_404(ExciseRate, pk=pk).delete()
    messages.success(request, _("Deleted."))
    return redirect("production:excise_rates")


def _shift(month: datetime.date, step: int) -> datetime.date:
    if step < 0:
        return (month - datetime.timedelta(days=1)).replace(day=1)
    return (month.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)


@permission(view=VIEW)
def month_page(request):
    """The month's excise on sales: by group and product — units sold, export aside, litres, the rate, UZS and USD;
    the «Дт-Кт» row it credits."""
    from finance_saber.settlements.models import DtKtRow

    month = parse_date(f"{request.GET.get('month', '')}-01") or timezone.localdate().replace(day=1)
    with request_memo():
        report = excise.build(month)
    rows = DtKtRow.objects.filter(collects_excise=True, is_active=True)
    return render(request, "production/excise_month.html", {
        "report": report, "month": month, "previous_month": _shift(month, -1), "next_month": _shift(month, 1),
        "rows": rows, "can_edit": request.user.has_perms(CHANGE),
    })  # fmt: skip
