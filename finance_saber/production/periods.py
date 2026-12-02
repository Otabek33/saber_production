"""Closing a period: once a month is closed, nothing of it can change.

Like 1C's «дата запрета изменения»: one date, ``closed until``, and nothing dated on or before it
can be added, changed, cancelled or deleted — production runs, material receipts, shipments and
stock movements (write-offs, counts), with their lines; the cash desks' and the bank's operations
and the exchange rates; landed costs, purchases, sales; and the month's «Дт-Кт» entries,
compensations, accruals, typed balance lines, the «ОС» register and the loaded workbook (by
their ``month``). Plans are not records: they stay open. Closing the month on the balance
sheet closes it here too. Each closing (and reopening) is a new ClosedPeriod row, so the history
of who closed what, and who reopened it, stays. Saving a record unchanged (an import loading the
same figures again) is not a change.

Enforced in three places, so nothing slips through:
* forms with a date say so at once, next to the date (OpenPeriodFormMixin);
* every save and delete of those records is checked (``guard``, connected in apps.py), so an
  import, a cancel button or the admin site can't change a closed month either;
* a view that runs into it anyway shows the message instead of an error page
  (PeriodClosedMiddleware); with ATOMIC_REQUESTS nothing of that request is saved.

Closing: whoever has «Закрытие периода» (Finance, the Director). Reopening: the superuser only.
"""

import datetime

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models.signals import pre_delete, pre_save
from django.shortcuts import redirect
from django.utils import formats
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _


class PeriodClosed(ValidationError):
    pass


def closed_until() -> datetime.date | None:
    """The last day that can't be changed, or None when nothing is closed."""
    from .models import ClosedPeriod

    latest = ClosedPeriod.objects.order_by("-created_at", "-pk").first()
    return latest.closed_until if latest else None


def is_closed(date: datetime.date | None, until: datetime.date | None = None) -> bool:
    until = until if until is not None else closed_until()
    return bool(date and until and date <= until)


def message(until: datetime.date) -> str:
    return _("The period up to %(date)s is closed: records dated then can't be added or changed.") % {
        "date": formats.date_format(until, "d.m.Y")
    }


def check(*dates) -> None:
    """Raise PeriodClosed if any of these dates is in the closed period."""
    until = closed_until()
    if until and any(is_closed(date, until) for date in dates):
        raise PeriodClosed(message(until), code="period_closed")


# --- Every save and delete ---------------------------------------------------------------------


def _dates(instance, before=None) -> list:
    """The record's date (or month), and its date before this change (a date moved out of a closed month)."""
    from .models import MaterialReceiptLine, ProductShipmentLine, RunLine

    parents = {RunLine: "run", MaterialReceiptLine: "receipt", ProductShipmentLine: "shipment"}
    for model, attr in parents.items():
        if isinstance(instance, model):
            parent = getattr(instance, attr, None)
            return [parent.date] if parent is not None else []
    field = "date" if hasattr(instance, "date") else "month"
    dates = [getattr(instance, field)]
    if before is not None:
        dates.append(getattr(before, field))
    return dates


def _unchanged(instance, before) -> bool:
    """Whether saving changes nothing (every stored field as it is), e.g. an import loading the same row again."""
    if before is None:
        return False
    for field in instance._meta.concrete_fields:
        if getattr(field, "auto_now", False) or field.primary_key:
            continue
        if getattr(instance, field.attname) != getattr(before, field.attname):
            return False
    return True


# Fields that say nothing about stock or money: they may change in a closed period too.
FREE_FIELDS = frozenset({"received_on"})


def guard(sender, instance, **kwargs):
    if kwargs.get("raw"):
        return  # loading fixtures
    fields = kwargs.get("update_fields")
    if fields and set(fields) <= FREE_FIELDS:
        return
    until = closed_until()
    if until is None:
        return
    before = type(instance)._default_manager.filter(pk=instance.pk).first() if instance.pk else None
    deleting = "update_fields" not in kwargs  # pre_delete sends no update_fields
    if not deleting and _unchanged(instance, before):
        return
    if any(is_closed(date, until) for date in _dates(instance, before)):
        raise PeriodClosed(message(until), code="period_closed")


def guarded_models() -> tuple:
    """Every model whose records belong to a day (``date``) or a month (``month``) and close with it."""
    from finance_saber.cashbook.models import ExchangeRate, Operation
    from finance_saber.payroll.models import DebtEntry
    from finance_saber.purchases.models import Bill
    from finance_saber.reporting.models import Accrual, BalanceInput, BalanceWorkbook, FixedAssetLine
    from finance_saber.sales.models import Sale
    from finance_saber.settlements.models import Compensation, DtKtEntry, OpeningBalance

    from .models import (
        ExciseRate,
        LandedCost,
        MaterialMove,
        MaterialReceipt,
        MaterialReceiptLine,
        ProductionRun,
        ProductMove,
        ProductPurchase,
        ProductShipment,
        ProductShipmentLine,
        RunLine,
    )

    return (
        ProductionRun, RunLine, MaterialReceipt, MaterialReceiptLine, ProductShipment, ProductShipmentLine,
        MaterialMove, ProductMove, LandedCost, ProductPurchase, Operation, ExchangeRate, Sale, Bill, DtKtEntry,
        Compensation, OpeningBalance, Accrual, BalanceInput, BalanceWorkbook, FixedAssetLine, DebtEntry, ExciseRate,
    )  # fmt: skip


def connect():
    for model in guarded_models():
        pre_save.connect(guard, sender=model, dispatch_uid=f"periods.save.{model.__name__}")
        pre_delete.connect(guard, sender=model, dispatch_uid=f"periods.delete.{model.__name__}")


# --- Forms and views ---------------------------------------------------------------------------


class OpenPeriodFormMixin:
    """A form's ``date`` (and, when editing, the record's own date) must be in an open period."""

    def clean_date(self):
        date = self.cleaned_data.get("date")
        instance = getattr(self, "instance", None)
        original = getattr(instance, "date", None) if instance is not None and instance.pk else None
        check(date, original)
        return date


class PeriodClosedMiddleware:
    """Turn a closed-period refusal into a message on the page the user came from."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        if not isinstance(exception, PeriodClosed):
            return None
        messages.error(request, " ".join(exception.messages))
        back = request.META.get("HTTP_REFERER", "")
        if back and url_has_allowed_host_and_scheme(back, {request.get_host()}, require_https=request.is_secure()):
            return redirect(back)
        return redirect(request.path if request.method == "POST" else "production:close")


def months(until: datetime.date | None, today: datetime.date, back: int = 12) -> list[dict]:
    """The last ``back`` months, newest first, each with whether it is closed."""
    first = today.replace(day=1)
    result = []
    for _step in range(back):
        end = (first + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)
        result.append({"month": first, "end": end, "closed": is_closed(end, until), "current": first <= today <= end})
        first = (first - datetime.timedelta(days=1)).replace(day=1)
    return result
