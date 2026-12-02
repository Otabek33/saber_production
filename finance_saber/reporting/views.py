"""Financial reports: the expenses report, the report lines, and linking cash-book categories to them."""

import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.db import transaction
from django.db.models import Count
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import formats, timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.utils.translation import pgettext
from django.views.decorators.http import require_POST

from finance_saber.cashbook import exports
from finance_saber.cashbook.models import Category
from finance_saber.core.memo import memo_on_get
from finance_saber.core.permissions import permission

from . import balance_opening, balance_output, balance_prices, expenses, lines, stock_zone, turnover
from .forms import ReportLineForm
from .models import ReportLine, Section

VIEW = "reporting.view_reportline"
EDIT = ("reporting.add_reportline", "reporting.change_reportline")
LINK = "cashbook.change_category"


def _month(request) -> datetime.date:
    """The month asked for (?month=YYYY-MM), else the last finished one."""
    month = parse_date((request.GET.get("month") or request.POST.get("month") or "") + "-01")
    if month:
        return month
    return (timezone.localdate().replace(day=1) - datetime.timedelta(days=1)).replace(day=1)


def _months(month):
    return (month - datetime.timedelta(days=1)).replace(day=1), (month + datetime.timedelta(days=32)).replace(day=1)


@permission(view=VIEW)
def expenses_page(request):
    """The expenses report of a month: each report line in USD, cash / bank / bills."""
    month = _month(request)
    start, end = expenses.month_span(month)
    report = expenses.build(start, end)
    if request.GET.get("export") == "xlsx":
        return _expenses_xlsx(report, month)
    previous, following = _months(month)
    return render(
        request,
        "reporting/expenses.html",
        {"report": report, "month": month, "previous_month": previous, "next_month": following},
    )


def _expenses_xlsx(report, month):
    headers = [
        _("Section"),
        _("Line"),
        _("Excel code"),
        "CASH",
        _("Bank"),
        pgettext("expenses column", "Other"),
        _("Total"),
    ]
    rows = []
    for block in report.expenses + report.income:
        for row in block.rows:
            if row.total:
                rows.append([
                    block.label, row.label, row.line.code,
                    *(expenses.money(row.cells[column].usd) for column in expenses.COLUMNS), expenses.money(row.total),
                ])  # fmt: skip
        rows.append([block.label, _("Total"), None, *(expenses.money(v) for v in block.totals.values()),
                     expenses.money(block.total)])  # fmt: skip
    for row in report.unlinked:
        cells = [expenses.money(row.cells[column].usd) for column in expenses.COLUMNS]
        rows.append([_("Not linked yet"), row.label, None, *cells, expenses.money(row.total)])
    sheet = exports.Sheet(_("Expenses report"), headers, rows, money_columns={3, 4, 5, 6})
    return exports.xlsx_response(f"expenses-{month:%Y-%m}.xlsx", [sheet])


@permission(view=VIEW)
def expense_detail(request):
    """The operations behind one figure of the expenses report."""
    month = _month(request)
    start, end = expenses.month_span(month)
    line_pk = request.GET.get("line", "")
    line = get_object_or_404(ReportLine, pk=line_pk) if line_pk.isdigit() else None
    column = request.GET.get("column") if request.GET.get("column") in expenses.COLUMNS else ""
    categories = [int(pk) for pk in request.GET.get("categories", "").split(",") if pk.isdigit()]
    items = expenses.detail(start, end, line, column, categories)
    total = sum((item["usd"] or expenses.ZERO) for item in items)
    in_pnl = None
    if line is not None and line.with_vat:  # the P&L takes a bank payment without its 12 % VAT, as «Расходы» does
        from .pnl import VAT_SHARE

        def taken(item):
            operation = item.get("operation")
            bank = operation is not None and expenses.column_of(operation) == "bank"
            return (item["usd"] or expenses.ZERO) * (VAT_SHARE if bank else 1)

        in_pnl = sum((taken(item) for item in items), expenses.ZERO)
    return render(
        request,
        "reporting/expense_detail.html",
        {"month": month, "line": line, "column": column, "items": items, "total": total, "in_pnl": in_pnl},
    )  # fmt: skip


@permission(view=VIEW)
def lines_page(request):
    """The report lines by section, with how many cash-book categories each has."""
    rows = ReportLine.objects.annotate(category_count=Count("categories"))
    sections = [
        (section, label, [line for line in rows if line.section == section]) for section, label in Section.choices
    ]
    return render(
        request,
        "reporting/lines.html",
        {"sections": sections, "unlinked": Category.objects.filter(report_line__isnull=True, is_active=True).count()},
    )


@permission(view=VIEW, change=EDIT)
def line_form(request, pk=None):
    line = get_object_or_404(ReportLine, pk=pk) if pk else None
    form = ReportLineForm(request.POST or None, instance=line)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, _("Saved."))
        return redirect("reporting:lines")
    return render(request, "reporting/line_form.html", {"form": form, "line": line})


@permission(view=VIEW, change=LINK)
def mapping(request):
    """Link each cash-book category to a report line: a suggestion where there is one, a person confirms."""
    month = _month(request)
    start, end = expenses.month_span(month)
    categories = list(
        Category.objects.select_related("article", "report_line").annotate(operation_count=Count("operations"))
        .order_by("article__kind", "article__position", "article__name", "name")
    )  # fmt: skip
    active_lines = list(ReportLine.objects.filter(is_active=True))
    by_name = {line.name: line for line in active_lines}
    if request.method == "POST":
        valid = {str(line.pk): line for line in active_lines}
        changed = 0
        with transaction.atomic():
            for category in categories:
                value = request.POST.get(f"category_{category.pk}")
                if value is None:
                    continue
                new = valid.get(value)
                if new != category.report_line:
                    category.report_line = new
                    category.save(update_fields=["report_line"])
                    changed += 1
        messages.success(request, _("Saved: %(count)s categories linked or changed.") % {"count": changed})
        return redirect(f"{request.path}?month={month:%Y-%m}")
    totals = expenses.category_totals(start, end)
    rows = []
    for category in categories:
        suggestion = lines.suggest(category, by_name) if category.report_line is None else None
        rows.append({
            "category": category, "selected": category.report_line or suggestion, "suggested": suggestion is not None,
            "usd": totals.get(category.pk),
        })  # fmt: skip
    groups = [
        (section, label, [line for line in active_lines if line.section == section])
        for section, label in Section.choices
    ]
    return render(
        request,
        "reporting/mapping.html",
        {
            "rows": rows, "groups": groups, "month": month,
            "linked": sum(1 for row in rows if row["category"].report_line),
            "suggested": sum(1 for row in rows if row["suggested"]),
        },
    )  # fmt: skip


# --- «Зона сборки»: stock by month in quantity and USD ---------------------------------------------

COSTS = "production.view_costs"
PRICES_EDIT = ("production.change_material", "production.change_product")
ZONE_COLUMNS = ("opening", "income", "other_in", "outgo", "other_out", "closing")


def _zone_links(zone):
    """For each line: the movements behind each column, on the movements page."""
    from django.urls import reverse

    start, end = stock_zone.month_span(zone.month)
    base = reverse("production:moves")
    receipts = reverse("production:receipts")
    batches = reverse("production:batches")
    for block in (zone.goods, zone.materials):
        for line in block.lines:
            line.links = {}
            for column, kinds in stock_zone.KINDS[block.target].items():
                kind = f"&kind={kinds[0]}" if len(kinds) == 1 else ""
                line.links[column] = (f"{base}?target={block.target}&item={line.item.pk}{kind}"
                                      f"&from={start.isoformat()}&to={end.isoformat()}")  # fmt: skip
            if block.target == stock_zone.MATERIALS:  # its receipts: supplier, price without VAT, landed costs
                line.links["income"] = (f"{receipts}?material={line.item.pk}&from={start.isoformat()}"
                                        f"&to={end.isoformat()}")  # fmt: skip
            else:  # its batches of the month («Выпуск за день»)
                line.links["income"] = (f"{batches}?product={line.item.pk}&from={start.isoformat()}"
                                        f"&to={end.isoformat()}")  # fmt: skip


@permission(view=COSTS)
def stock_zone_page(request):
    """«Зона сборки»: finished goods and materials of a month, opening → movements → closing, in USD."""
    month = _month(request)
    zone = stock_zone.build(month)
    costs = stock_zone.production_costs(month)
    if request.GET.get("export") == "xlsx":
        return _zone_xlsx(zone, costs)
    _zone_links(zone)
    previous, following = _months(month)
    editing = request.GET.get("edit") == "others" and request.user.has_perms(OTHERS_EDIT)
    if editing:  # the inputs show what is typed (or loaded from «БАЛАНС») for the month, not the counts
        typed = stock_zone.typed_others(month)
        for line in zone.goods.lines:
            line.typed_in, line.typed_out = typed.get(line.item.pk, (None, None))
    return render(
        request,
        "reporting/stock_zone.html",
        {
            "zone": zone,
            "month": month,
            "previous_month": previous,
            "next_month": following,
            "costs": costs,
            "cost_total": stock_zone.cost_totals(costs),
            "editing": editing,
        },
    )


@permission(view=COSTS)
def stock_card(request, target, pk):
    """One material's or product's stock card for a month: the report's figures, every movement with the stock
    after it, its stock now and — a material — the deliveries it is in stock from."""
    from finance_saber.production.models import Material, Product

    if target not in (stock_zone.MATERIALS, stock_zone.PRODUCTS):
        raise Http404
    item = get_object_or_404(Material if target == stock_zone.MATERIALS else Product, pk=pk)
    month = _month(request)
    found = stock_zone.card(target, item, month)
    previous, following = _months(month)
    start, end = stock_zone.month_span(month)
    return render(request, "reporting/stock_card.html", {
        "card": found, "month": month, "previous_month": previous, "next_month": following,
        "back": f"{reverse('reporting:stock_zone')}?month={month:%Y-%m}",
        "moves_url": f"{reverse('production:moves')}?target={target}&item={pk}&from={start:%Y-%m-%d}&to={end:%Y-%m-%d}",
        "unit": item.unit if target == stock_zone.MATERIALS else "шт",
    })  # fmt: skip


OTHERS_EDIT = ("production.add_productmove", "production.change_productmove")


@require_POST
@permission(change=OTHERS_EDIT)
def stock_others(request):
    """The finished goods' «Приход прочие» and «Расход прочие» of a month, as typed on the report."""
    month = _month(request)
    back = f"{reverse('reporting:stock_zone')}?month={month:%Y-%m}"
    values = {}
    for key, raw in request.POST.items():
        side, _sep, pk = key.partition("-")
        if side in ("in", "out") and pk.isdigit():
            text = raw.replace(" ", "").replace(" ", "").replace(",", ".").strip()
            try:
                quantity = Decimal(text) if text else Decimal(0)
            except InvalidOperation:
                messages.error(request, _("Not a number: «%(value)s».") % {"value": raw})
                return redirect(f"{back}&edit=others")
            if quantity < 0:
                messages.error(request, _("Type the quantity without a sign: «%(value)s».") % {"value": raw})
                return redirect(f"{back}&edit=others")
            values.setdefault(int(pk), [Decimal(0), Decimal(0)])[0 if side == "in" else 1] = quantity
    changed = stock_zone.save_others(month, values, request.user)
    messages.success(request, _("Saved: %(count)s products.") % {"count": changed})
    return redirect(back)


def _zone_xlsx(zone, costs):
    money = stock_zone.money
    titles = [
        pgettext("stock zone", "Opening"),
        _("Receipt"),
        _("Other receipt"),
        _("Issue"),
        _("Other issue"),
        _("Closing"),
    ]
    headers = [_("Name"), _("Unit")]
    for title in titles:
        headers += [f"{title}: {_('quantity')}", f"{title}: USD"]
    headers.append(_("Price, USD"))
    sheets = []
    for block, title in ((zone.goods, _("Finished goods")), (zone.materials, _("Materials"))):
        rows = []
        for line in block.lines:
            row = [str(line.item), line.unit]
            for _name, cell in line.cells:
                row += [cell.quantity, money(cell.usd)]
            row.append(line.price.quantize(Decimal("0.000001")) if line.price else None)
            rows.append(row)
        totals = [_("Total"), None]
        for column in ZONE_COLUMNS:
            totals += [None, money(block.total(column))]
        rows.append(totals)
        sheets.append(exports.Sheet(title, headers, rows, money_columns={3, 5, 7, 9, 11, 13}))
    headers = [_("Product"), _("Made, units"), _("Imported materials"), _("Local materials"), _("Origin not set"),
               _("Bottling"), _("Marking"), _("Total"), _("Per unit")]  # fmt: skip
    rows = [[str(row.product), row.units, *(money(row.parts[part]) for part in stock_zone.COST_PARTS),
             money(row.total), row.per_unit.quantize(Decimal("0.0001")) if row.per_unit else None]
            for row in costs + [stock_zone.cost_totals(costs)]]  # fmt: skip
    rows[-1][0] = _("Total")
    sheets.append(exports.Sheet(_("Production cost"), headers, rows, money_columns={2, 3, 4, 5, 6, 7}))
    return exports.xlsx_response(f"stock-zone-{zone.month:%Y-%m}.xlsx", sheets)


@require_POST
@permission(change=PRICES_EDIT)
def stock_prices(request):
    """Prices from «БАЛАНС» («Зона сборки», «Остаток н-к»): materials' «Учётная цена» and products' opening cost."""
    month = _month(request)
    back = f"{reverse('reporting:stock_zone')}?month={month:%Y-%m}"
    upload = request.FILES.get("file")
    if upload is None or not upload.name.lower().endswith(".xlsx") or upload.size > 20 * 1024 * 1024:
        messages.error(request, _("Choose the «БАЛАНС» workbook as an .xlsx file (20 MB at most)."))
        return redirect(back)
    try:
        rows = balance_prices.read(upload)
    except balance_prices.WorkbookError:
        messages.error(request, _("This workbook has no «Зона сборки» sheet with «Остаток н-к» columns."))
        return redirect(back)
    result = balance_prices.apply(rows, replace=bool(request.POST.get("replace")))
    return render(request, "reporting/stock_prices.html", {"result": result, "month": month, "back": back})


OPENING_EDIT = ("production.add_materialmove", "production.change_materialmove")


@require_POST
@permission(change=OPENING_EDIT)
def stock_opening(request):
    """The materials' month from «БАЛАНС» («Зона сборки»): opening at its price, usage and corrections, so the
    stock report starts where the workbook did and the month's receipts are Приход."""
    month = _month(request)
    back = f"{reverse('reporting:stock_zone')}?month={month:%Y-%m}"
    upload = request.FILES.get("file")
    if upload is None or not upload.name.lower().endswith(".xlsx") or upload.size > 20 * 1024 * 1024:
        messages.error(request, _("Choose the «БАЛАНС» workbook as an .xlsx file (20 MB at most)."))
        return redirect(back)
    try:
        result = balance_opening.load(upload, month, request.user, dry_run=bool(request.POST.get("dry_run")))
    except balance_prices.WorkbookError:
        messages.error(request, _("This workbook has no «Зона сборки» sheet with «Остаток н-к» columns."))
        return redirect(back)
    return render(request, "reporting/stock_opening.html", {"result": result, "month": month, "back": back})


OUTPUT_EDIT = ("production.add_productionrun", "production.change_productionrun")


@require_POST
@permission(change=OUTPUT_EDIT)
def stock_output(request):
    """A month's production from «БАЛАНС» («Зона сборки», «Приход.»), as history batches."""
    month = _month(request)
    back = f"{reverse('reporting:stock_zone')}?month={month:%Y-%m}"
    upload = request.FILES.get("file")
    if upload is None or not upload.name.lower().endswith(".xlsx") or upload.size > 20 * 1024 * 1024:
        messages.error(request, _("Choose the «БАЛАНС» workbook as an .xlsx file (20 MB at most)."))
        return redirect(back)
    try:
        rows = balance_output.read(upload)
    except balance_prices.WorkbookError:
        messages.error(request, _("This workbook has no «Зона сборки» sheet with «Остаток н-к» columns."))
        return redirect(back)
    result = balance_output.load(rows, month, request.user)
    name = formats.date_format(month, "F Y")
    if result.closed:
        messages.error(request, _("%(month)s is closed (Закрытие периода): reopen it to load its production.") % {
            "month": name})  # fmt: skip
        return redirect(back)
    messages.success(request, _(
        "Production of %(month)s loaded: %(created)s batches added, %(updated)s updated, %(units)s units."
    ) % {"month": name, "created": len(result.created), "updated": len(result.updated),
         "units": formats.number_format(result.units, use_l10n=True, force_grouping=True)})  # fmt: skip
    if result.kept:
        products = ", ".join(str(product) for product, _units in result.kept)
        messages.info(request, _("Batches entered here already, left as they are: %(products)s.") % {
            "products": products})  # fmt: skip
    if result.not_found:
        names = ", ".join(f"{row.label} ({row.quantity})" for row in result.not_found)
        messages.warning(request, _("No such product here, not loaded: %(names)s.") % {"names": names})
    return redirect(back)


@permission(view=VIEW)
def turnover_page(request):
    """«Оборот»: the month's money by code and by account, in USD, as the «Фин оборот» workbook's sheet."""
    month = _month(request)
    report = turnover.build(month)
    if request.GET.get("export") == "xlsx":
        return _turnover_xlsx(report)
    previous, following = _months(month)
    return render(
        request,
        "reporting/turnover.html",
        {"report": report, "month": month, "previous_month": previous, "next_month": following},
    )


@permission(view=VIEW)
def turnover_detail(request):
    """The operations behind one row of «Оборот» (a company, a line): each on the accounts it moved, in USD."""
    from django.http import Http404

    month = _month(request)
    report = turnover.build(month)
    row = turnover.find(report, request.GET.get("row", ""))
    if row is None:
        raise Http404
    entries = sorted(row.entries, key=lambda entry: (entry.operation.date, entry.operation.pk))
    columns = [column for column in report.columns if any(column.key in entry.cells for entry in entries)]
    previous, following = _months(month)
    return render(
        request,
        "reporting/turnover_detail.html",
        {"report": report, "row": row, "entries": entries, "columns": columns, "month": month,
         "previous_month": previous, "next_month": following,
         "money_in": -sum((e.total for e in entries if e.total < 0), Decimal(0)),
         "money_out": sum((e.total for e in entries if e.total > 0), Decimal(0))},
    )  # fmt: skip


def _turnover_xlsx(report):
    money = expenses.money
    headers = [_("Code"), _("Name"), *(column.label for column in report.columns), _("Total")]
    rows = []
    for group, items in report.groups:
        rows.append([None, group, *([None] * (len(report.columns) + 1))])
        for row in items:
            rows.append([row.code, row.label, *(money(row.cells[column.key]) for column in report.columns),
                         money(row.total)])  # fmt: skip
    rows.append([turnover.FX_CODE, _("Exchange difference"), *(money(report.fx[c.key]) for c in report.columns),
                 money(report.fx_total)])  # fmt: skip
    rows.append([None, _("Total"), *(money(report.with_fx[c.key]) for c in report.columns),
                 money(report.grand_total + report.fx_total)])  # fmt: skip
    rows.append([150, _("Opening balance"), *(money(c.opening) for c in report.columns), money(report.opening_total)])
    rows.append([150, _("Closing balance"), *(money(c.closing) for c in report.columns), money(report.closing_total)])
    sheet = exports.Sheet(_("Turnover"), headers, rows, money_columns=set(range(2, len(headers))))
    return exports.xlsx_response(f"turnover-{report.month:%Y-%m}.xlsx", [sheet])


@permission(view=COSTS)
def sales_page(request):
    """«Продажа»: the month's sales by organisation and product — revenue, cost at the month's average, margin,
    compensations, profit — from the shipments loaded from SmartUp, with the checks against stock and the plan."""
    from . import sales

    month = _month(request)
    report = sales.build(month)
    view = request.GET.get("by") if request.GET.get("by") in ("organisations", "products", "channels") else (
        "organisations"
    )  # fmt: skip
    if request.GET.get("export") == "xlsx":
        return _sales_xlsx(report)
    previous, following = _months(month)
    return render(request, "reporting/sales.html", {
        "report": report, "month": month, "previous_month": previous, "next_month": following, "view": view,
    })  # fmt: skip


def _sales_xlsx(report):
    """As the workbook's «Продажа»: an organisation's row, then its products; then the products and the channels."""

    def usd(value):
        return None if value is None else round(value, 2)

    headers = [_("Organisation"), _("Product"), _("Units"), _("Price with VAT, USD"), _("Revenue with VAT, USD"),
               _("VAT, USD"), _("Revenue without VAT, USD"), _("Cost per unit, USD"), _("Cost, USD"), _("Margin, USD"),
               _("Margin, %"), _("Compensations, USD"), _("Profit, USD")]  # fmt: skip

    def cells(label, product, figures, compensation=None, profit=None):
        return [label, product, figures.units, usd(figures.price), usd(figures.revenue_vat), usd(figures.vat),
                usd(figures.revenue), usd(figures.unit_cost), usd(figures.cost), usd(figures.margin),
                usd(figures.percent), usd(compensation), usd(profit)]  # fmt: skip

    rows = []
    for org in report.organisations:
        rows.append(cells(org.label, "", org.figures, org.compensation, org.profit))
        rows += [cells("", item.product.name, item.figures) for item in org.items]
    rows.append(cells(_("Total"), "", report.total, report.compensation, report.profit))
    products = [cells("", item.product.name, item.figures) + [item.plan] for item in report.products]
    channels = [cells(channel, "", figures) for channel, figures in report.channels]
    money = set(range(3, 13))
    return exports.xlsx_response(f"sales-{report.month:%Y-%m}.xlsx", [
        exports.Sheet(_("By organisation"), headers, rows, money_columns=money),
        exports.Sheet(_("By product"), [*headers, _("Plan, units")], products, money_columns=money),
        exports.Sheet(_("By channel"), headers, channels, money_columns=money),
    ])  # fmt: skip


# The report pages' actions, each its own on the Roles page: typing figures, loading workbooks, closing a month.
BALANCE_EDIT = ("reporting.edit_balance",)
LOAD = "reporting.load_workbooks"
CLOSE = "reporting.close_month"


def _need(request, perm):
    """A POST doing what the user may not: refused (the page itself only needs viewing)."""
    from django.core.exceptions import PermissionDenied

    if perm and not request.user.has_perm(perm):
        raise PermissionDenied


def _can(request) -> dict:
    return {"can_edit": request.user.has_perms(BALANCE_EDIT), "can_load": request.user.has_perm(LOAD),
            "can_close": request.user.has_perm(CLOSE)}  # fmt: skip


@permission(view="reporting.view_reportline")
@memo_on_get
def balance_sheet_page(request):
    """The balance sheet (Form №1) at a month's end or on any day, beside the workbook's «Баланс»; finance types what
    the system has no records of, closes a month and reopens it."""
    from django.contrib import messages as flash

    from . import balance_sheet, daily
    from .models import BalanceClose, BalanceInput, BalanceWorkbook

    day = parse_date(request.GET.get("date") or request.POST.get("date") or "")
    month = day.replace(day=1) if day else _month(request)
    month_end = expenses.month_span(month)[1]
    day = day or month_end
    here = f"{reverse('reporting:balance_sheet')}?month={month:%Y-%m}"
    if request.method == "POST":
        action = request.POST.get("action")
        _need(request, {"workbook": LOAD, "opening": CLOSE, "inputs": BALANCE_EDIT[0], "close": CLOSE}.get(action))
        if action == "workbook" and request.FILES.get("file"):
            try:
                count = balance_sheet.load_workbook(request.FILES["file"], month)
            except balance_sheet.BalanceWorkbookError as error:
                flash.error(request, str(error))
            else:
                flash.success(request, _("The workbook's balance sheet for the month is loaded: %(count)s lines.")
                              % {"count": count})  # fmt: skip
        elif action == "opening":  # the previous month's end, as the workbook opens this one
            previous = balance_sheet.previous_month(month)
            lines = BalanceWorkbook.objects.filter(form="balance", month=month)
            figures = {line.code: str(line.start) for line in lines if line.start is not None}
            if figures:
                BalanceClose.objects.update_or_create(
                    month=previous, defaults={"figures": figures, "closed_by": request.user}
                )
                flash.success(request, _("The opening is the workbook's: %(month)s is closed with its figures.")
                              % {"month": formats.date_format(previous, "F Y")})  # fmt: skip
        elif action == "inputs":
            if BalanceClose.objects.filter(month=month).exists() or balance_sheet.locked(month):
                flash.error(request, _("The month is closed: reopen it to change its figures."))
            else:
                register = balance_sheet.fixed_assets(month) is not None  # lines 100–110 come from «ОС» then
                for code in sorted(balance_sheet.TYPED | {balance_sheet.FIXED_START}):
                    if register and code in balance_sheet.FIXED:
                        continue
                    raw = (request.POST.get(f"input-{code}") or "").replace(" ", "").replace("\xa0", "")
                    raw = raw.replace(",", ".")
                    if raw == "":
                        BalanceInput.objects.filter(month=month, code=code).delete()
                        continue
                    try:
                        amount = Decimal(raw)
                    except InvalidOperation:
                        flash.error(request, _("Line %(code)s: not a number.") % {"code": code})
                        continue
                    BalanceInput.objects.update_or_create(
                        month=month, code=code, defaults={"amount": amount, "updated_by": request.user}
                    )
                flash.success(request, _("Saved."))
        elif action == "close":
            if month_end >= timezone.localdate():
                flash.error(request, _("A month can be closed once it is over."))
            else:
                balance_sheet.close(month, request.user, request.POST.get("note", "").strip())
                flash.success(
                    request,
                    _(
                        "%(month)s is closed: its balance sheet keeps these figures and nothing of "
                        "the month can be changed."
                    )
                    % {"month": formats.date_format(month, "F Y")},
                )
        elif action == "reopen":
            note = request.POST.get("note", "").strip()
            if not request.user.is_superuser:
                flash.error(request, _("Only the administrator can reopen a closed month."))
            elif not note:
                flash.error(request, _("Say why the month is reopened."))
            else:
                balance_sheet.reopen(month, request.user, note)
                flash.success(request, _("%(month)s is open again (and the months after it).")
                              % {"month": formats.date_format(month, "F Y")})  # fmt: skip
        return redirect(here)
    sheet = balance_sheet.build(day)
    editing = (request.GET.get("edit") == "1" and sheet.is_month_end and not sheet.closed
               and request.user.has_perms(BALANCE_EDIT))  # fmt: skip
    typed_here = {entry.code: entry.amount for entry in BalanceInput.objects.filter(month=month)}
    previous, following = _months(month)
    differences = [item for item in sheet.assets + sheet.liabilities
                   if item.code and not item.total and item.difference]  # fmt: skip
    owed_by_pnl = net_profit = None
    if sheet.is_month_end:  # line 650 against what the P&L makes of it
        from . import pnl

        lines = pnl.build(month).by_code
        owed_by_pnl, net_profit = lines["230"].amount, lines["200"].amount
    return render(request, "reporting/balance_sheet.html", {
        "sheet": sheet, "month": month, "day": day, "month_end": month_end, "previous_month": previous,
        "next_month": following, "editing": editing, "typed_here": typed_here, "differences": differences,
        "owed_by_pnl": owed_by_pnl, "net_profit": net_profit, "history": daily.month_history(month),
        "locked": balance_sheet.locked(month), "month_over": month_end < timezone.localdate(),
        **_can(request),
        "has_workbook": BalanceWorkbook.objects.filter(form="balance", month=month).exists(),
        "needs_opening": not sheet.previous_closed
        and BalanceWorkbook.objects.filter(form="balance", month=month).exists(),
    })  # fmt: skip


@permission(view="reporting.view_reportline")
@memo_on_get
def profit_and_loss_page(request):
    """«ОФР» (Form №2) of a month from the system, each line opened into its report lines and «Дт-Кт» rows, beside the
    workbook's; and what owed to the founders comes to, against the balance sheet's 650."""
    from django.contrib import messages as flash

    from . import balance_sheet, daily, pnl

    month = _month(request)
    if request.method == "POST" and request.FILES.get("file"):
        _need(request, LOAD)
        try:
            balance_sheet.load_workbook(request.FILES["file"], month)
        except balance_sheet.BalanceWorkbookError as error:
            flash.error(request, str(error))
        else:
            flash.success(request, _("The workbook's «ОФР» and «Баланс» for the month are loaded."))
        return redirect(f"{reverse('reporting:profit_and_loss')}?month={month:%Y-%m}")
    statement = pnl.build(month)
    previous, following = _months(month)
    return render(request, "reporting/profit_and_loss.html", {
        "statement": statement, "month": month, "previous_month": previous, "next_month": following,
        "history": daily.month_history(month), **_can(request),
        "open_line": request.GET.get("open", ""),
    })  # fmt: skip


@permission(view="reporting.view_reportline")
def fixed_assets_page(request):
    """«Основные средства»: the month's register from the workbook's «ОС» — each asset's start, what came in and went
    out, its depreciation and what it is left at; the balance sheet's lines 100–120 are its sums."""
    from django.contrib import messages as flash

    from . import balance_sheet, register
    from .models import FixedAssetLine

    month = _month(request)
    here = f"{reverse('reporting:fixed_assets')}?month={month:%Y-%m}"
    if request.method == "POST" and request.POST.get("action") in ("links", "keep"):
        _need(request, BALANCE_EDIT[0])
    if request.method == "POST" and request.POST.get("action") == "links":
        from finance_saber.settlements.models import DtKtRow

        rows = DtKtRow.objects.in_bulk()
        first = register.previous_closing(month) is None  # the register's first month: its opening may be corrected
        for line in FixedAssetLine.objects.filter(month=month):
            opening = (request.POST.get(f"opening-{line.pk}") or "").replace(" ", "").replace(" ", "")
            if first and opening:
                try:
                    value = Decimal(opening.replace(",", ".")).quantize(Decimal("0.01"))
                except InvalidOperation:
                    flash.error(request, _("%(name)s: the opening is not a number.") % {"name": line.name})
                else:
                    if value != line.opening:
                        line.opening = value
                        line.opening_price = value / line.opening_quantity if line.opening_quantity else Decimal(0)
            value = request.POST.get(f"paid-{line.pk}")
            if value is not None:
                line.paid_from = rows.get(int(value)) if value.isdigit() else None
            life = (request.POST.get(f"life-{line.pk}") or "").strip()
            if f"life-{line.pk}" in request.POST:
                line.useful_life = int(life) if life.isdigit() and int(life) > 0 else None
            cost = (request.POST.get(f"cost-{line.pk}") or "").replace(" ", "").replace(" ", "").replace(",", ".")
            if f"cost-{line.pk}" in request.POST:
                try:
                    line.cost = Decimal(cost) if cost else None
                except InvalidOperation:
                    flash.error(request, _("%(name)s: the initial cost is not a number.") % {"name": line.name})
            line.work_out_depreciation()
            line.save(update_fields=["paid_from", "useful_life", "cost", "depreciation", "opening", "opening_price"])
        register.sync_next(month)  # the next month opens with this one's closing
        flash.success(request, _("Saved: depreciation worked out, and the «Дт-Кт» rows credited with what came in."))
        return redirect(here)
    if request.method == "POST" and request.POST.get("action") == "keep":
        count = register.keep(month)
        if count:
            flash.success(request, _("The month's register is kept: %(count)s assets, opening at last month's closing.")
                          % {"count": count})  # fmt: skip
        return redirect(here)
    if request.method == "POST" and request.FILES.get("file"):
        _need(request, LOAD)
        import openpyxl

        try:
            book = openpyxl.load_workbook(request.FILES["file"], read_only=True, data_only=True)
        except Exception:  # not a readable .xlsx
            flash.error(request, _("The file is not a readable .xlsx workbook."))
        else:
            count = balance_sheet.load_fixed_assets(book, month)
            if count:
                flash.success(request, _("The «ОС» register is loaded: %(count)s assets.") % {"count": count})
            else:
                flash.error(request, _("The workbook has no «ОС» sheet, or it lists no assets."))
        return redirect(f"{reverse('reporting:fixed_assets')}?month={month:%Y-%m}")
    lines, source = register.register(month)
    totals = register.totals(lines)
    differences = register.opening_differences(month, lines) if source == register.STORED else []
    previous_end = None
    if source == register.STORED and register.previous_closing(month) is None:  # no register before: line 120
        previous_end = balance_sheet.figures_at(month - datetime.timedelta(days=1)).get("120")
    start_difference = (totals["opening"] - previous_end) if previous_end is not None else None
    if start_difference is not None and abs(start_difference) < 1:
        start_difference = None
    from finance_saber.production import periods

    locked = periods.is_closed(month)
    previous, following = _months(month)
    # Each «Дт-Кт» row assets were paid from: what it was paid this month, what came in, what is left
    payments = []
    linked = {line.paid_from_id for line in lines if line.paid_from_id}
    if linked:
        from finance_saber.settlements import dtkt

        for row_line in dtkt.build(month).lines:
            if row_line.row.pk in linked:
                closing = row_line.closing
                status = "settled" if abs(closing) < Decimal("0.01") else ("ahead" if closing > 0 else "owed")
                payments.append({"row": row_line.row, "paid": row_line.turnover_debit, "status": status,
                                 "received": row_line.assets_received, "closing": closing})  # fmt: skip
    from finance_saber.settlements.models import DtKtRow

    return render(request, "reporting/fixed_assets.html", {
        "month": month, "previous_month": previous, "next_month": following, "lines": lines, "totals": totals,
        "source": source, "differences": differences, "locked": locked,
        "editable": source == register.STORED and request.user.has_perms(BALANCE_EDIT),
        "opening_editable": source == register.STORED and request.user.has_perms(BALANCE_EDIT)
        and register.previous_closing(month) is None and not locked,
        "previous_end": previous_end, "start_difference": start_difference, "payments": payments,
        "rows": DtKtRow.objects.filter(is_active=True).order_by("name") if request.user.has_perms(BALANCE_EDIT)
        else [], **_can(request),
    })  # fmt: skip


@permission(view="reporting.view_reportline")
@memo_on_get
def comparison_page(request):
    """«Сравнительный отчёт» (the workbook's «Срав.таб»): months side by side — the system's where it has them in
    full, the workbook's before; finance loads the workbook's «Срав.таб» for the months before the system."""
    from django.contrib import messages as flash

    from . import comparison

    if request.method == "POST" and request.FILES.get("file"):
        _need(request, LOAD)
        try:
            count = comparison.load_workbook(request.FILES["file"])
        except comparison.ComparisonError as error:
            flash.error(request, _(str(error)))
        else:
            flash.success(request, _("«Срав.таб» is loaded: %(count)s months.") % {"count": count})
        return redirect(request.get_full_path())
    today = timezone.localdate()
    presets = (3, 6, 12, 24)
    span = int(request.GET["months"]) if request.GET.get("months", "").isdigit() else None
    last = parse_date(f"{request.GET.get('to', '')}-01") or today.replace(day=1)
    if span:  # the last N months, this one included
        span = min(max(span, 1), 36)
        first = last
        for _step in range(span - 1):
            first = (first - datetime.timedelta(days=1)).replace(day=1)
    else:
        first = parse_date(f"{request.GET.get('from', '')}-01")
        if first is None:
            span = 6
            first = last
            for _step in range(span - 1):
                first = (first - datetime.timedelta(days=1)).replace(day=1)
    if first > last:
        first, last = last, first
    months = comparison.months_between(first, last)[-36:]  # three years at most on one page
    report = comparison.build(months)
    if request.GET.get("export") == "xlsx":
        return _comparison_xlsx(report)
    return render(request, "reporting/comparison.html", {
        "report": report, "first": months[0], "last": months[-1], "today": today, "presets": presets, "span": span,
        **_can(request),
    })  # fmt: skip


def _comparison_xlsx(report):
    headers = [_("Name")]
    for month in report.months:
        headers += [formats.date_format(month, "F Y"), ""]
    rows = []
    for row in report.rows:
        values = [row.title if row.total else f"    {row.label}"]
        for cell in row.series:
            values += [round(cell.value, 2) if cell and cell.value is not None else None,
                       round(cell.second, 4) if cell and cell.second is not None else None]  # fmt: skip
        rows.append(values)
    money = set(range(1, len(headers)))
    sheet = exports.Sheet(_("Comparative report"), headers, rows, money_columns=money)
    return exports.xlsx_response(exports.dated_filename("comparative_report"), [sheet])


@permission(view="reporting.view_reportline")
@memo_on_get
def finance_overview_page(request):
    """The finance dashboard: the month's P&L and balance sheet in headline figures beside the month before, a year's
    trend, where the money is, what the month was spent on, and what needs attention before closing it."""
    from . import finance_overview

    month = _month(request)
    overview = finance_overview.build(month, request.user)
    previous, following = _months(month)
    bridge = []  # each step as a floating bar: a total from zero, a change from the running total before it
    for label, amount, running, kind, url in overview.bridge:
        start = 0.0 if kind == "total" else float(running - amount)
        bridge.append({"label": str(label), "start": round(start), "end": round(float(running)), "kind": kind,
                       "amount": round(float(amount)), "url": url})  # fmt: skip
    return render(request, "reporting/finance_overview.html", {
        "overview": overview, "month": month, "previous_month": previous, "next_month": following,
        "today": timezone.localdate(), "bridge": bridge,
    })  # fmt: skip


@permission(view="reporting.view_reportline")
@memo_on_get
def summary_page(request):
    """«Свод по критериям» (the workbook's «Свод»): the company month by month — volume, revenue, profit, expenses,
    net profit and the founders' account — the system's months from it, the earlier ones from the workbook."""
    from django.contrib import messages as flash

    from . import summary

    if request.method == "POST" and request.FILES.get("file"):
        _need(request, LOAD)
        try:
            count = summary.load_workbook(request.FILES["file"])
        except summary.SummaryError as error:
            flash.error(request, _(str(error)))
        else:
            flash.success(request, _("«Свод» is loaded: %(count)s months.") % {"count": count})
        return redirect(reverse("reporting:summary"))
    today = timezone.localdate()
    first = summary.first_month() or today.replace(month=1, day=1)
    refresh = request.GET.get("refresh") == "1"
    years = summary.build(first, today.replace(day=1), refresh=refresh)
    if refresh:  # worked out again: back to the plain address, so a reload doesn't do it again
        return redirect(f"{reverse('reporting:summary')}?year={request.GET.get('year', '')}")
    if request.GET.get("export") == "xlsx":
        return _summary_xlsx(years)
    chosen = (
        int(request.GET["year"]) if request.GET.get("year", "").isdigit() else (years[0].year if years else today.year)
    )
    view = summary.year_view(years, chosen)
    return render(request, "reporting/summary.html", {
        "years": years, "view": view, "chosen": chosen, "headline": summary.headline(years),
        "built_at": min((month.built_at for year in years for month in year.months if month.built_at), default=None),
        **_can(request),
    })  # fmt: skip


def _summary_xlsx(years):
    from . import summary

    headers = [_("Month"), _("Source"), *[str(label) for _key, _letter, label, _group, _kind in summary.COLUMNS]]
    rows = []
    for year in reversed(years):
        for month in year.months:
            rows.append(
                [
                    month.month.strftime("%m.%Y"),
                    month.source,
                    *[round(value, 4) if value is not None else None for _key, value, _url, _kind in month.cells],
                ]
            )
        rows.append(
            [
                str(year.year),
                _("Year"),
                *[round(value, 4) if value is not None else None for _key, value, _growth, _kind in year.cells],
            ]
        )
    sheet = exports.Sheet(_("Summary"), headers, rows, money_columns=set(range(2, len(headers))))
    return exports.xlsx_response(exports.dated_filename("summary"), [sheet])
