import datetime
from decimal import Decimal

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.formats import date_format
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from finance_saber.cashbook import exports
from finance_saber.cashbook.forms import HandbookUploadForm
from finance_saber.cashbook.handbooks import HandbookError
from finance_saber.cashbook.models import Company
from finance_saber.core.permissions import permission
from finance_saber.reporting import turnover

from . import akt, dtkt, ledger, openings
from . import compensations as compensations_module
from . import dtkt_import as dtkt_import_module
from .forms import (
    ENTRY_KINDS,
    CompensationForm,
    CompensationUploadForm,
    DtKtEntriesForm,
    DtKtRowForm,
    DtKtUploadForm,
    OpeningBalanceForm,
)
from .models import Compensation, DtKtEntry, DtKtRow, EntryKind, OpeningBalance, Section

VIEW = "settlements.view_openingbalance"
CHANGE = ("settlements.add_openingbalance", "settlements.change_openingbalance")
IMPORT, EXPORT = "settlements.import_settlements", "settlements.export_settlements"


def _may_export(request):
    """An Excel download takes the data out: its own action on the Roles page."""
    from django.core.exceptions import PermissionDenied

    if not request.user.has_perm(EXPORT):
        raise PermissionDenied


def _filter(rows, params):
    """The balances list's filters: debtors, creditors or all; a name or INN."""
    show = params.get("show", "")
    if show == "debtors":
        rows = [row for row in rows if row.balance > 0]
    elif show == "creditors":
        rows = [row for row in rows if row.balance < 0]
    elif show != "all":
        rows = [row for row in rows if row.balance]
    if query := params.get("q", "").strip().casefold():
        rows = [row for row in rows if query in row.partner.name.casefold() or query in row.partner.inn]
    return rows


@permission(view=VIEW)
def balances(request):
    """Every partner with what it was shipped, returned and paid, and what it owes at the end of a day."""
    on_date = parse_date(request.GET.get("date") or "") or timezone.localdate()
    rows = _filter(ledger.balances(on_date), request.GET)
    if request.GET.get("export") == "xlsx":
        _may_export(request)
        return _balances_xlsx(rows, on_date)
    totals = {
        name: sum((getattr(row, name) for row in rows), Decimal(0))
        for name in ("opening", "shipped", "returned", "purchased", "received", "paid", "balance")
    }
    totals["owed_to_us"] = sum((row.balance for row in rows if row.balance > 0), Decimal(0))
    totals["owed_by_us"] = -sum((row.balance for row in rows if row.balance < 0), Decimal(0))
    return render(
        request,
        "settlements/balances.html",
        {
            "rows": rows,
            "on_date": on_date,
            "totals": totals,
            "upload_form": HandbookUploadForm(),
            "counting_start": ledger.counting_start(),
        },
    )


def _balances_xlsx(rows, on_date):
    headers = [
        _("Partner"), _("INN"), _("Opening balance"), _("Shipped"), _("Returned"), _("Purchased"), _("Received"),
        _("Paid"), _("Balance"), _("Last movement"),
    ]  # fmt: skip
    data = [
        [
            row.partner.name, row.partner.inn, row.opening, row.shipped, row.returned, row.purchased, row.received,
            row.paid, row.balance, row.last_date,
        ]
        for row in rows
    ]  # fmt: skip
    sheet = exports.Sheet(_("Settlements"), headers, data, money_columns=(2, 3, 4, 5, 6, 7, 8))
    return exports.xlsx_response(f"{_('Settlements')} {on_date.isoformat()}.xlsx", [sheet])


@permission(view=VIEW, change=CHANGE)
def statement(request, pk):
    """A partner's акт сверки for a period: opening balance, every document and payment, closing balance."""
    company = get_object_or_404(Company, pk=pk)
    partner = company.head
    if partner != company:
        return redirect("settlements:statement", pk=partner.pk)
    opening_balance = OpeningBalance.objects.filter(company=partner).first()
    form = OpeningBalanceForm(
        request.POST or None,
        instance=opening_balance or OpeningBalance(company=partner, created_by=request.user),
        initial={} if opening_balance else {"date": timezone.localdate().replace(day=1)},
    )
    if request.method == "POST":
        if "remove" in request.POST and request.user.has_perm("settlements.delete_openingbalance"):
            if opening_balance:
                opening_balance.delete()
                messages.success(request, _("Opening balance removed."))
            return redirect("settlements:statement", pk=partner.pk)
        if form.is_valid():
            form.save()
            messages.success(request, _("Opening balance saved."))
            return redirect("settlements:statement", pk=partner.pk)

    today = timezone.localdate()
    date_from = parse_date(request.GET.get("from") or "")
    date_to = parse_date(request.GET.get("to") or "") or today
    result = ledger.statement(partner, date_from, date_to)
    if request.GET.get("export") == "xlsx":
        _may_export(request)
        ours = Company.objects.filter(is_own=True).first()
        name = f"{_('Reconciliation statement')} {partner.name[:60]} {date_to.isoformat()}.xlsx"
        return exports.attachment(akt.akt_bytes(result, ours), name)
    periods = {
        "month": (today.replace(day=1), today),
        "quarter": (today.replace(month=(today.month - 1) // 3 * 3 + 1, day=1), today),
        "year": (today.replace(month=1, day=1), today),
    }
    return render(
        request,
        "settlements/statement.html",
        {
            "partner": partner,
            "statement": result,
            "form": form,
            "opening_balance": opening_balance,
            "periods": periods,
            "filials": partner.filials.count(),
            "date_to": date_to,
        },
    )


@require_POST
@permission(view=VIEW, change=IMPORT)
def openings_import(request):
    """Load partners' opening balances from Excel (the file of Download opening balances, filled in)."""
    form = HandbookUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        for error in form.errors.get("file", []):
            messages.error(request, error)
        return redirect("settlements:balances")
    try:
        report = openings.load_openings(form.cleaned_data["file"], request.user, form.cleaned_data["dry_run"])
    except HandbookError as error:
        messages.error(request, str(error))
        return redirect("settlements:balances")
    if report.errors:
        shown = " ".join(report.errors[:10]) + (" …" if len(report.errors) > 10 else "")
        messages.error(request, _("Nothing was saved: %(errors)s") % {"errors": shown})
    elif report.saved:
        messages.success(request, _("Opening balances loaded: %(count)s.") % {"count": report.saved_count})
    else:
        messages.info(
            request, _("Checked, nothing was saved: %(count)s opening balances.") % {"count": report.saved_count}
        )
    return redirect("settlements:balances")


@permission(view=EXPORT)
def openings_export(request):
    """Every partner's opening balance as an Excel file, to fill in and load back."""
    return exports.xlsx_response(exports.dated_filename(_("Opening balances")), [openings.openings_sheet()])


# --- «Дт-Кт»: each firm's debit and credit for a month, in USD ---------------------------------------


def _month(request) -> datetime.date:
    """The month asked for (?month=YYYY-MM), else the last finished one."""
    month = parse_date((request.GET.get("month") or request.POST.get("month") or "") + "-01")
    if month:
        return month
    return (timezone.localdate().replace(day=1) - datetime.timedelta(days=1)).replace(day=1)


def _months(month):
    return (month - datetime.timedelta(days=1)).replace(day=1), dtkt.next_month(month)


@permission(view=VIEW)
def dtkt_page(request):
    """«Дт-Кт» of a month: every firm's opening, the month's debit and credit by kind, and its closing."""
    month = _month(request)
    report = dtkt.build(month)
    if request.GET.get("export") == "xlsx":
        _may_export(request)
        return _dtkt_xlsx(report)
    previous, following = _months(month)
    return render(
        request,
        "settlements/dtkt.html",
        {"report": report, "month": month, "previous_month": previous, "next_month": following,
         "upload_form": DtKtUploadForm(initial={"month": month}),
         "has_rows": DtKtRow.objects.exists()},
    )  # fmt: skip


def _dtkt_xlsx(report):
    money = lambda value: round(value, 2)  # noqa: E731
    sides = [(kind, side) for kind in dtkt.KINDS for side in ("debit", "credit")]
    labels = dict(EntryKind.choices) | {"cash": _("Cash"), "bank": _("Transfers")}
    headers = [_("Code"), _("Name"), _("Opening debit"), _("Opening credit"),
               *(f"{labels[kind]}: {_('debit') if side == 'debit' else _('credit')}" for kind, side in sides),
               _("Exchange difference"), _("Turnover debit"), _("Turnover credit"), _("Closing debit"),
               _("Closing credit")]  # fmt: skip
    rows = []
    for part in report.parts:
        rows.append([None, part.label, *([None] * (len(headers) - 2))])
        for line in part.lines:
            code = (
                line.row.company_code
                if line.row.company_code is not None
                else (line.row.line.code if line.row.line else None)
            )
            rows.append([code, line.row.name, money(line.opening_debit), money(line.opening_credit),
                         *(money(line.cell(side, kind)) for kind, side in sides), money(line.fx),
                         money(line.turnover_debit), money(line.turnover_credit), money(line.closing_debit),
                         money(line.closing_credit)])  # fmt: skip
    sheet = exports.Sheet("Дт-Кт", headers, rows, money_columns=set(range(2, len(headers))))
    return exports.xlsx_response(f"dt-kt-{report.month:%Y-%m}.xlsx", [sheet])


@permission(view=VIEW, change=CHANGE)
def dtkt_row(request, pk):
    """One row of «Дт-Кт» in a month: its money from the cash desks and the bank, its entries, its months."""
    row = get_object_or_404(DtKtRow.objects.select_related("line"), pk=pk)
    month = _month(request)
    entries = {entry.kind: entry for entry in DtKtEntry.objects.filter(row=row, month=month)}
    initial = {"warehouse_auto": EntryKind.WAREHOUSE not in entries}
    for kind, entry in entries.items():
        if kind == EntryKind.FX:
            initial["fx"] = entry.credit - entry.debit
        else:
            initial[f"{kind}_debit"], initial[f"{kind}_credit"] = entry.debit, entry.credit
    form = DtKtEntriesForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        _save_entries(row, month, form.cleaned_data, request.user)
        messages.success(request, _("Saved."))
        return redirect(f"{request.path}?month={month:%Y-%m}")

    report = turnover.build(month)
    months = dtkt.history(row, month)
    line = months[-1][1] if months else None
    found = turnover.find(report, row.source) if row.source else None
    cash_keys = {column.key for column in report.columns if set(column.accounts) <= set(turnover.CASH)}
    operations = []
    for entry in sorted(found.entries if found else [], key=lambda entry: (entry.operation.date, entry.operation.pk)):
        cash = sum((value for key, value in entry.cells.items() if key in cash_keys), Decimal(0))
        bank = sum((value for key, value in entry.cells.items() if key not in cash_keys), Decimal(0))
        operations.append({"operation": entry.operation, "cash": cash, "bank": bank, "total": cash + bank})
    previous, following = _months(month)
    key = dtkt.row_key(row)
    documents = dtkt.documents_of(key, month) if key is not None else []
    breakdown = []
    if line:
        system, typed = _("cash desks and bank"), _("typed in or from the workbook")
        warehouse = _("shipments and receipts in the system") if line.warehouse_from_system else typed
        sources = {"cash": system, "bank": system, EntryKind.WAREHOUSE: warehouse}
        for kind in line.landed:
            sources[kind] = _("landed costs of imports")
        links = {}  # {kind: the page its amount comes from}
        if line.assets_received:
            sources[EntryKind.SERVICES] = _("fixed assets received («ОС» register)")
            links[EntryKind.SERVICES] = f"{reverse('reporting:fixed_assets')}?month={month:%Y-%m}"
        from finance_saber.payroll.models import PayrollMonth

        payroll = PayrollMonth.objects.filter(month=month, dtkt_row=row).first()
        if payroll is not None:  # the salaries row: credited from the month's payroll workbook
            sources[EntryKind.SERVICES] = _("the payroll workbook (%(file)s, %(when)s)") % {
                "file": payroll.file_name or "—",
                "when": date_format(timezone.localtime(payroll.loaded_at), "d.m.Y H:i"),
            }
            links[EntryKind.SERVICES] = f"{reverse('payroll:month')}?month={month:%Y-%m}"
        if line.excise is not None:  # the excise account: the month's excise on sales
            sources[EntryKind.OTHER] = _("excise on the month's sales (units × litres × the group's rate)")
            links[EntryKind.OTHER] = f"{reverse('production:excise_month')}?month={month:%Y-%m}"
        for kind in line.bottling:
            sources[kind] = (
                _("bottling by service tariffs") if kind not in line.landed else _("landed costs and bottling")
            )
        if row.collects_vat:
            typed_vat = DtKtEntry.objects.filter(row=row, month=month, kind=EntryKind.VAT).exists()
            sources[EntryKind.VAT] = _("every firm's VAT, and typed in") if typed_vat else _("every firm's VAT")
        elif line.warehouse_from_system and any(document.vat for document in documents):
            typed_vat = DtKtEntry.objects.filter(row=row, month=month, kind=EntryKind.VAT).exists()
            sources[EntryKind.VAT] = _("receipts' VAT, and typed in") if typed_vat else _("receipts' VAT")
        labels = {"cash": _("Cash"), "bank": _("Transfers")} | dict(EntryKind.choices)
        for kind in dtkt.KINDS:
            source = sources.get(kind, typed)
            breakdown.append((labels[kind], line.debit[kind], line.credit[kind], source, links.get(kind, "")))
        fx_debit, fx_credit = (-line.fx, Decimal(0)) if line.fx < 0 else (Decimal(0), line.fx)
        breakdown.append((labels[EntryKind.FX], fx_debit, fx_credit, typed, ""))
    vat_rows = []
    if row.collects_vat and line:
        for other in dtkt.build(month, report).lines:
            if (
                other.counted
                and not other.row.collects_vat
                and (other.debit[EntryKind.VAT] or other.credit[EntryKind.VAT])
            ):
                vat_rows.append(other)
        vat_rows.sort(key=lambda other: (-other.credit[EntryKind.VAT], other.row.name))
    return render(
        request,
        "settlements/dtkt_row.html",
        {"row": row, "month": month, "line": line, "months": months, "operations": operations, "form": form,
         "documents": documents, "documents_total": _documents_total(documents),
         "workbook_difference": _workbook_difference(line, documents),
         "source_label": found.label if found else "", "previous_month": previous, "next_month": following,
         "breakdown": breakdown, "vat_rows": vat_rows, "compensations": _compensations_of(row, month, report)},
    )  # fmt: skip


def _compensations_of(row, month, report):
    """The month's distributor compensations of the row's company code, with the rate."""
    if row.company_code is None or not Compensation.objects.filter(month=month).exists():
        return []
    checks, _rate = compensations_module.check(month, dtkt.build(month, report))
    return [item for item in checks if item.row is not None and item.row.pk == row.pk]


def _workbook_difference(line, documents):
    """The documents' warehouse (debit less credit) less the workbook's, when the workbook's was set aside; None
    within a cent."""
    if line is None or line.workbook_warehouse is None:
        return None
    total = _documents_total(documents)
    # Receipts the workbook keeps in «Услуги» (OU7's sugar) are in the documents' credit, not in its warehouse.
    difference = (total["debit"] - total["credit"]) - (line.workbook_warehouse - line.workbook_services_moved)
    return difference if abs(difference) >= Decimal("0.01") else None


def _documents_total(documents) -> dict:
    return {
        "debit": sum((document.debit for document in documents), Decimal(0)),
        "credit": sum((document.credit for document in documents), Decimal(0)),
        "vat": sum((document.vat for document in documents), Decimal(0)),
    }


def _save_entries(row, month, data, user):
    for kind in ENTRY_KINDS:
        debit, credit = data.get(f"{kind}_debit") or Decimal(0), data.get(f"{kind}_credit") or Decimal(0)
        if kind == EntryKind.WAREHOUSE:  # typed in, even 0, it replaces the system's shipments and receipts
            keep = not data.get("warehouse_auto")
        else:
            keep = debit or credit
        if keep:
            DtKtEntry.objects.update_or_create(
                row=row, month=month, kind=kind, defaults={"debit": debit, "credit": credit, "created_by": user}
            )
        else:
            DtKtEntry.objects.filter(row=row, month=month, kind=kind).delete()
    fx = data.get("fx") or Decimal(0)
    if fx:
        debit, credit = (-fx, Decimal(0)) if fx < 0 else (Decimal(0), fx)
        DtKtEntry.objects.update_or_create(
            row=row, month=month, kind=EntryKind.FX, defaults={"debit": debit, "credit": credit, "created_by": user}
        )
    else:
        DtKtEntry.objects.filter(row=row, month=month, kind=EntryKind.FX).delete()


@permission(view=VIEW, change=CHANGE)
def dtkt_row_edit(request, pk=None):
    """Add a row to «Дт-Кт» (a new firm or item), or change one: its section, name, where its money comes from."""
    row = get_object_or_404(DtKtRow, pk=pk) if pk else None
    month = _month(request)
    if row is None:
        section = request.GET.get("section") or Section.GROUP
        last = DtKtRow.objects.filter(section=section).order_by("-position").first()
        row = DtKtRow(section=section, opening_month=month, position=(last.position + 1) if last else 0)
    form = DtKtRowForm(request.POST or None, instance=row)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        messages.success(request, _("Saved."))
        return redirect(f"{reverse('settlements:dtkt_row', args=[saved.pk])}?month={month:%Y-%m}")
    return render(request, "settlements/dtkt_row_form.html", {"form": form, "row": row, "month": month})


@require_POST
@permission(view=VIEW, change=IMPORT)
def dtkt_import(request):
    """Load a month of «Дт-Кт» from the workbook (its «ДтКт-Сырье» and «Дт-Кт Внутр.Гр.» sheets)."""
    form = DtKtUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect("settlements:dtkt")
    try:
        result = dtkt_import_module.load(
            form.cleaned_data["file"], form.cleaned_data.get("month"), request.user, form.cleaned_data["dry_run"]
        )
    except HandbookError as error:
        messages.error(request, str(error))
        return redirect("settlements:dtkt")
    return render(request, "settlements/dtkt_import.html", {"result": result})


# --- Distributor compensations (compensations.py) ------------------------------------------------------------


def _compensation_totals(checks) -> dict:
    fields = ("sales", "salaries", "salary_part", "omd", "promotions", "defects", "total", "vat", "with_vat")
    totals = {name: sum((getattr(item.compensation, name) for item in checks), Decimal(0)) for name in fields}
    totals["usd"] = sum((item.usd or Decimal(0) for item in checks), Decimal(0))
    totals["services"] = sum((item.services for item in checks if item.row is not None), Decimal(0))
    totals["difference"] = sum((item.difference for item in checks if item.difference is not None), Decimal(0))
    return totals


@permission(view=VIEW, change=CHANGE)
def compensations(request):
    """The month's distributor compensations, as the «Компенсация» workbook, beside their «Услуги» in «Дт-Кт»."""
    month = _month(request)
    form = CompensationUploadForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        upload = form.cleaned_data["file"]
        chosen = form.cleaned_data.get("month") or compensations_module.month_of(upload.name)
        if chosen is None:
            form.add_error("month", _("Choose the month: the file's name doesn't say it."))
        else:
            try:
                result = compensations_module.load(upload, chosen, request.user, form.cleaned_data["dry_run"])
            except HandbookError as error:
                form.add_error("file", str(error))
            else:
                text = _("%(count)s distributors for %(month)s.") % {
                    "count": len(result.loaded), "month": date_format(result.month, "F Y")}  # fmt: skip
                if result.saved:
                    messages.success(request, _("Loaded: ") + text)
                    if result.differences:
                        messages.warning(request, _("Totals that differ from the file: %(names)s.") % {
                            "names": ", ".join(item.compensation.name for item in result.differences)})  # fmt: skip
                    return redirect(f"{reverse('settlements:compensations')}?month={result.month:%Y-%m}")
                messages.info(request, _("Checked, nothing was saved: ") + text)
    checks, rate = compensations_module.check(month)
    previous, following = _months(month)
    return render(
        request,
        "settlements/compensations.html",
        {"month": month, "checks": checks, "rate": rate, "totals": _compensation_totals(checks), "form": form,
         "previous_month": previous, "next_month": following,
         "unmatched": [item for item in checks if item.compensation.company_id is None]},
    )  # fmt: skip


@permission(view=VIEW, change=CHANGE)
def compensation(request, pk=None):
    """A distributor's compensation: the calculation step by step, its agents, and the sums to change."""
    item = get_object_or_404(Compensation.objects.prefetch_related("agents"), pk=pk) if pk else None
    month = item.month if item else _month(request)
    form = CompensationForm(request.POST or None, instance=item, initial={"month": month} if not item else None)
    if request.method == "POST" and form.is_valid():
        saved = form.save(commit=False)
        saved.created_by = saved.created_by or request.user
        saved.save()
        if saved.company and saved.name:
            compensations_module.remember(saved.name, saved.company)
        messages.success(request, _("Saved."))
        return redirect("settlements:compensation", pk=saved.pk)
    check = None
    if item:
        check = next((found for found in compensations_module.check(item.month)[0] if found.compensation.pk == item.pk),
                     None)  # fmt: skip
    return render(request, "settlements/compensation.html", {"item": item, "form": form, "check": check,
                                                             "month": month})  # fmt: skip


@require_POST
@permission(view=VIEW, change="settlements.delete_compensation")
def compensation_delete(request, pk):
    item = get_object_or_404(Compensation, pk=pk)
    item.delete()
    messages.success(request, _("Deleted."))
    return redirect(f"{reverse('settlements:compensations')}?month={item.month:%Y-%m}")
