"""Salaries: the month's payroll, the staff, a person's card, the departments by month, staff debts — and loading
the month's payroll workbook (importer.py)."""

import datetime
from collections import defaultdict
from decimal import Decimal

from django.contrib import messages
from django.db.models import Count, Max, Q, Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.translation import gettext as _

from finance_saber.core.permissions import permission

from . import importer
from .models import Employee, PayrollMonth, SalaryRate

VIEW = "payroll.view_payrollmonth"
CHANGE = ("payroll.add_payrollmonth", "payroll.change_payrollmonth")  # loading the payroll
ADD_DEBT, DELETE_DEBT = "payroll.add_debtentry", "payroll.delete_debtentry"  # the staff debts ledger
ZERO = Decimal(0)


def _month(request) -> datetime.date | None:
    text = request.GET.get("month", "")
    try:
        return datetime.date(int(text[:4]), int(text[5:7]), 1)
    except ValueError:
        return None


def _chosen(request):
    """The payroll month asked for (?month=YYYY-MM) — None when that month isn't loaded — else the latest loaded."""
    month = _month(request)
    if month is not None:
        return PayrollMonth.objects.filter(month=month).first()
    return PayrollMonth.objects.first()


def _step(month: datetime.date, by: int) -> datetime.date:
    return (
        (month + datetime.timedelta(days=32)).replace(day=1)
        if by > 0
        else (month - datetime.timedelta(days=1)).replace(day=1)
    )


@permission(view=VIEW)
def month_page(request):
    """The month's payroll: headcount and totals, the departments, each person by department."""
    payroll = _chosen(request)
    months = list(PayrollMonth.objects.values_list("month", flat=True))
    shown = payroll.month if payroll else (_month(request) or datetime.date.today().replace(day=1))
    context = {"payroll": payroll, "months": months, "shown": shown, "previous_month": _step(shown, -1),
               "next_month": _step(shown, 1)}  # fmt: skip
    if payroll is not None:
        lines = list(payroll.lines.select_related("employee"))
        groups = defaultdict(list)
        for line in lines:
            groups[line.group or "—"].append(line)
        fields = ("total", "to_receive", "paid", "cash", "to_card", "extra", "overtime")

        def total(items, name):
            return sum((getattr(item, name) or ZERO for item in items), ZERO)

        sections = [{"label": label, "lines": items, "count": len(items),
                     **{name: total(items, name) for name in fields},
                     "deductions": sum((item.deductions for item in items), ZERO)}
                    for label, items in sorted(groups.items(), key=lambda pair: -total(pair[1], "total"))]  # fmt: skip
        totals = {name: total(lines, name) for name in fields}
        totals["deductions"] = sum((line.deductions for line in lines), ZERO)
        totals["count"] = len(lines)
        totals["average"] = totals["total"] / len(lines) if lines else ZERO
        departments = [{"label": label, "uzs": Decimal(uzs), "usd": Decimal(usd), "counted": counted}
                       for label, uzs, usd, counted in payroll.departments]  # fmt: skip
        context |= {"sections": sections, "totals": totals, "departments": departments,
                    "debts": payroll.debts.count(), "drivers": payroll.drivers.all(),
                    "advances": payroll.advances.all()}  # fmt: skip
    return render(request, "payroll/month.html", context)


@permission(view=VIEW)
def employees_page(request):
    """The staff: who works (or worked), where, since when, at what salary."""
    status = request.GET.get("status", Employee.Status.WORKING)
    query = request.GET.get("q", "").strip()
    firm = request.GET.get("firm", "")
    staff = Employee.objects.annotate(salary=Max("rates__month"))
    if status in Employee.Status.values:
        staff = staff.filter(status=status)
    if firm:
        staff = staff.filter(firm=firm)
    if query:
        staff = staff.filter(Q(name__icontains=query) | Q(position__icontains=query) | Q(group__icontains=query))
    staff = list(staff.order_by("group", "name"))
    latest = {}
    for rate in SalaryRate.objects.filter(employee__in=staff).order_by("month"):
        latest[rate.employee_id] = rate
    groups = defaultdict(list)
    for employee in staff:
        employee.current = latest.get(employee.pk)
        groups[employee.group or "—"].append(employee)
    counts = Employee.objects.aggregate(working=Count("pk", filter=Q(status=Employee.Status.WORKING)),
                                        dismissed=Count("pk", filter=Q(status=Employee.Status.DISMISSED)))  # fmt: skip
    return render(request, "payroll/employees.html", {
        "groups": sorted(groups.items()), "status": status, "query": query, "firm": firm, "counts": counts,
        "total": len(staff), "firms": Employee.objects.exclude(firm="").values_list("firm", flat=True).distinct(),
    })  # fmt: skip


@permission(view=VIEW)
def employee_page(request, pk):
    """One person: who they are, their salary month by month, each month's payroll line, their debts."""
    employee = get_object_or_404(Employee, pk=pk)
    rates = list(employee.rates.all())
    lines = list(employee.lines.select_related("payroll").order_by("-payroll__month"))
    from . import debts as ledger
    from .forms import DebtEntryForm

    debts = ledger.history(employee)
    chart = {
        "labels": [rate.month.strftime("%m.%Y") for rate in rates],
        "values": [float(rate.amount) for rate in rates],
    }
    first = rates[0].amount if rates else None
    current = rates[-1].amount if rates else None
    growth = (current - first) / first * 100 if first and current is not None else None
    return render(request, "payroll/employee.html", {
        "employee": employee, "rates": rates, "lines": lines, "debts": debts, "chart": chart, "current": current,
        "growth": growth, "paid_total": sum((line.total or ZERO for line in lines), ZERO),
        "debt_now": debts[-1][1] if debts else ZERO, "can_edit": request.user.has_perm(ADD_DEBT),
        "can_delete": request.user.has_perm(DELETE_DEBT),
        "here": f"{reverse('payroll:employee', args=[employee.pk])}#debt",
        "loan_form": DebtEntryForm(initial={"kind": "loan", "employee": employee.pk,
                                            "date": datetime.date.today().isoformat()}),
        "repay_form": DebtEntryForm(initial={"kind": "repayment", "employee": employee.pk, "method": "cash",
                                             "date": datetime.date.today().isoformat()}),
    })  # fmt: skip


@permission(view=VIEW)
def departments_page(request):
    """«Свод по участкам»: the salary fund, headcount and average salary of each department, month by month."""
    rows = (SalaryRate.objects.values("month", "employee__group")
            .annotate(fund=Sum("amount"), people=Count("employee", distinct=True)).order_by("month"))  # fmt: skip
    months = sorted({row["month"] for row in rows})[-12:]
    groups = defaultdict(dict)
    for row in rows:
        if row["month"] in months:
            groups[row["employee__group"] or "—"][row["month"]] = row
    table = []
    for label, by_month in groups.items():
        cells = []
        for month in months:
            row = by_month.get(month)
            fund = row["fund"] if row else None
            people = row["people"] if row else None
            cells.append({"fund": fund, "people": people, "average": fund / people if fund and people else None})
        table.append({"label": label, "cells": cells, "last": cells[-1]["fund"] or ZERO if cells else ZERO})
    table.sort(key=lambda item: -item["last"])
    totals = []
    for index in range(len(months)):
        fund = sum((item["cells"][index]["fund"] or ZERO for item in table), ZERO)
        people = sum((item["cells"][index]["people"] or 0 for item in table), 0)
        totals.append({"fund": fund, "people": people, "average": fund / people if people else None})
    chart = {"labels": [month.strftime("%m.%Y") for month in months],
             "series": [{"name": item["label"], "data": [float(cell["fund"] or 0) for cell in item["cells"]]}
                        for item in table[:8]]}  # fmt: skip
    return render(request, "payroll/departments.html", {"months": months, "table": table, "totals": totals,
                                                        "chart": chart})  # fmt: skip


@permission(view=VIEW)
def debts_page(request):
    """What staff owe — the ledger for a month: owed when it began, lent and repaid in it, owed at its end; a loan or a
    repayment typed here, a wrong one deleted; the payroll's deductions come by themselves."""
    from finance_saber.production.periods import PeriodClosed

    from . import debts
    from .forms import DebtEntryForm
    from .models import DebtEntry

    today = datetime.date.today()
    month = _month(request) or today.replace(day=1)
    here = f"{reverse('payroll:debts')}?month={month:%Y-%m}"
    form = None
    if request.method == "POST":
        from django.core.exceptions import PermissionDenied

        if not request.user.has_perm(DELETE_DEBT if request.POST.get("action") == "delete" else ADD_DEBT):
            raise PermissionDenied
        if request.POST.get("action") == "delete":
            entry = get_object_or_404(DebtEntry, pk=request.POST.get("entry"), payroll__isnull=True)
            try:
                entry.delete()
            except PeriodClosed as error:
                messages.error(request, " ".join(error.messages))
            else:
                messages.success(request, _("The entry is deleted."))
            return redirect(request.POST.get("next") or here)
        form = DebtEntryForm(request.POST)
        if form.is_valid():
            entry = form.save(commit=False)
            entry.method = form.cleaned_data.get("method") or ""
            entry.created_by = request.user
            try:
                entry.save()
            except PeriodClosed as error:
                messages.error(request, " ".join(error.messages))
            else:
                messages.success(request, _("%(kind)s of %(amount)s for %(name)s is entered.") % {
                    "kind": entry.get_kind_display(), "amount": f"{entry.amount:,.0f}".replace(",", " "),
                    "name": entry.employee.name})  # fmt: skip
                return redirect(request.POST.get("next") or here)
        messages.error(request, _("The entry isn't saved: check the fields."))
    rows = debts.month_view(month)
    totals = {name: sum((getattr(row, name) for row in rows), ZERO)
              for name in ("opening", "loans", "from_salary", "other_repaid", "closing")}  # fmt: skip
    totals["repaid"] = totals["from_salary"] + totals["other_repaid"]
    owed = sum((row.closing for row in rows if row.closing > 0), ZERO)
    overpaid = [row for row in rows if row.status == "overpaid"]
    sheet = PayrollMonth.objects.filter(month=month).first()
    unmatched = list(sheet.debts.filter(employee__isnull=True)) if sheet else []
    initial = {"date": min(today, _step(month, 1) - datetime.timedelta(days=1)).isoformat()}
    return render(request, "payroll/debts.html", {
        "month": month, "previous_month": _step(month, -1), "next_month": _step(month, 1), "rows": rows,
        "totals": totals, "owed": owed, "overpaid": overpaid, "unmatched": unmatched,
        "loan_form": form if form is not None and form.data.get("kind") == "loan" else
        DebtEntryForm(initial={**initial, "kind": "loan"}),
        "repay_form": form if form is not None and form.data.get("kind") == "repayment" else
        DebtEntryForm(initial={**initial, "kind": "repayment", "method": "cash"}),
        "can_edit": request.user.has_perm(ADD_DEBT), "can_delete": request.user.has_perm(DELETE_DEBT),
    })  # fmt: skip


@permission(view=CHANGE)
def upload_page(request):
    """Load the month's payroll workbook: check first (every sheet read, nothing saved), then keep it all."""
    from finance_saber.production.periods import PeriodClosed

    from .forms import PayrollUploadForm

    row = importer.salaries_row()
    result = None
    form = PayrollUploadForm(request.POST or None, request.FILES or None, initial={"dry_run": True})
    if request.method == "POST" and form.is_valid():
        upload = form.cleaned_data["file"]
        try:
            result = importer.read(upload, upload.name)
        except importer.PayrollError as error:
            messages.error(request, _(str(error)))
        else:
            result.month = form.cleaned_data.get("month") or result.month
            if result.month is None:
                messages.error(request, _("Choose the month: the workbook doesn't name it."))
            elif not form.cleaned_data["dry_run"]:
                try:
                    payroll = importer.load(result, result.month, row, request.user)
                except PeriodClosed as error:
                    messages.error(request, " ".join(error.messages))
                else:
                    text = _("%(month)s is loaded: %(people)s people, the salaries row credited with $ %(total)s.")
                    messages.success(request, text % {
                        "month": date_format(result.month, "F Y"), "people": payroll.lines.count(),
                        "total": f"{result.total:,.2f}".replace(",", " "),
                    })  # fmt: skip
                    return redirect(f"{reverse('payroll:month')}?month={result.month:%Y-%m}")
    current = None
    if result is not None and result.month and row is not None:
        from finance_saber.settlements.models import DtKtEntry, EntryKind

        current = DtKtEntry.objects.filter(row=row, month=result.month, kind=EntryKind.SERVICES).first()
    return render(request, "payroll/upload.html", {
        "form": form, "row": row, "result": result, "current": current, "history": PayrollMonth.objects.all()[:12],
    })  # fmt: skip
