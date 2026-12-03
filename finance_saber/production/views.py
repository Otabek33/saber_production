import calendar
import datetime
from decimal import Decimal

from django.contrib import messages
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, Prefetch, ProtectedError, Q, Sum, When
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, ListView, TemplateView, UpdateView

from finance_saber.cashbook import exports
from finance_saber.cashbook.handbooks import HandbookError
from finance_saber.cashbook.models import Company
from finance_saber.core import dashboard
from finance_saber.core.permissions import PermissionMixin, permission

from . import (
    capacity,
    costing,
    expiry,
    import_sheet,
    importer,
    landed,
    local_receipts,
    periods,
    recipe_excel,
    services,
    shipment_import,
    traceability,
)
from . import forms as forms_module
from . import overview as production_overview
from .forms import (
    MAX_WORKBOOK_SIZE,
    QUANTITY_BASED,
    BatchCorrectionForm,
    BatchCorrectionFormSet,
    CalculationForm,
    CalculationLineFormSet,
    DailyProductionForm,
    DayForm,
    ImportForm,
    ImportSheetUploadForm,
    LandedHeaderForm,
    LocalReceiptsUploadForm,
    MaterialAnalysisForm,
    MaterialForm,
    MaterialReceiptForm,
    MaterialUploadForm,
    MaterialWriteOffForm,
    ProductForm,
    ProductOpeningForm,
    ReceiptLineFormSet,
    RecipeFormSet,
    RecipeUploadForm,
    ShipmentForm,
    ShipmentLineFormSet,
    StockCountForm,
)
from .models import (
    LandedCost,
    LandedRule,
    Material,
    MaterialMove,
    MaterialOrderLine,
    MaterialReceipt,
    MaterialReceiptLine,
    Product,
    ProductionRun,
    ProductMove,
    ProductShipment,
    ProductShipmentLine,
    material_stock,
    materials_in_transit,
    product_stock,
)

PAGE_SIZE = 20


def selected_date(request) -> datetime.date:
    return parse_date(request.GET.get("date") or "") or timezone.localdate()


@permission(
    view="production.view_productionrun",
    change=("production.add_productionrun", "production.change_productionrun"),
)
def daily(request):
    """Fill in one day's production: a quantity per product, materials written off by recipe.

    GET shows the day (today by default). "Save as draft" keeps the quantities
    without touching stock. "Post" first shows what materials the quantities use
    and warns about any that would go below zero; the user then confirms, or it
    posts straight away when nothing runs short. Only posted production moves stock.
    """
    date = selected_date(request)
    products = Product.objects.filter(is_active=True, is_bought=False).prefetch_related("recipe")  # bought: purchased
    runs = ProductionRun.objects.filter(date=date).not_cancelled()
    initial = {run.product_id: run.quantity for run in runs}
    # Who bottles each product: as saved for the day, else whoever bottled its latest batch.
    from .tariffs import last_contractors

    contractors = last_contractors() | {run.product_id: run.contractor_id for run in runs if run.contractor_id}
    form = DailyProductionForm(request.POST or None, products=products, initial_quantities=initial,
                               initial_contractors=contractors)  # fmt: skip
    can_edit = request.user.has_perms(("production.add_productionrun", "production.change_productionrun"))
    if not can_edit:  # read-only: the day's figures are shown, not offered for editing
        for field in form.fields.values():
            field.disabled = True

    needs = []
    if request.method == "POST" and form.is_valid():
        quantities = form.quantities()
        post = "draft" not in request.POST
        needs = services.material_needs(quantities, date=date)
        if not post or not any(need.is_short for need in needs) or "confirm" in request.POST:
            changed = services.save_day(date, quantities, user=request.user, post=post,
                                        contractors=form.contractors())  # fmt: skip
            message = (
                _("Production for %(date)s posted: stock updated (%(count)s products changed).")
                if post
                else _("Production for %(date)s saved as a draft: stock is not affected until it is posted.")
            )
            messages.success(request, message % {"date": date.strftime("%d.%m.%Y"), "count": changed})
            return redirect(f"{reverse('production:daily')}?date={date.isoformat()}")
        messages.warning(request, _("Some materials would go below zero. Check them, then post anyway or correct."))
    elif request.method == "GET":
        # What the saved day used; stock already includes it, so pass the date to add it back first.
        needs = services.material_needs(
            {run.product: run.quantity for run in runs.select_related("product")}, date=date
        )

    total = sum(initial.values())
    possible = services.units_possible(products)
    saved = {run.product_id: run for run in runs}
    for product in form.products:  # its run (draft or posted) and, once posted, its batch
        run = saved.get(product.pk)
        product.run = run
        product.batch = (run, traceability.batch_code(run)) if run and run.is_posted else None
        if run is not None and run.is_posted:  # produced: corrected on its batch page, not here
            form.fields[form.field_name(product)].disabled = True
            form.fields[form.contractor_name(product)].disabled = True
    return render(
        request,
        "production/daily.html",
        {
            "date": date,
            "can_edit": can_edit,
            "day_form": DayForm(initial={"date": date}),
            "form": form,
            # (product, quantity field, how many units the stock allows)
            "rows": [(product, field, contractor, possible[product.pk]) for product, field, contractor in form.rows()],
            "needs": needs,
            "shortage": any(need.is_short for need in needs),
            "total": total,
            "drafts": [run for run in saved.values() if run.is_draft],
            "has_posted": any(run.is_posted for run in saved.values()),
            "previous_day": date - datetime.timedelta(days=1),
            "next_day": date + datetime.timedelta(days=1),
        },
    )


@permission(
    view="production.view_productionrun",
    change=("production.add_productionrun", "production.change_productionrun"),
)
def calculation(request, date, product_pk):
    """The production calculation (Калькуляция производства) of one product on one day.

    First the recipe of this production: norms per 1000 l for raw materials and per
    unit for packaging, the production defect and the allowed loss; then how much
    was brewed and produced. Saving records the production with this recipe; if it
    is the product's latest production, the product's recipe becomes these norms
    too, so the next production starts from them.
    """
    day = parse_date(date)
    if day is None:
        raise Http404
    product = get_object_or_404(Product, pk=product_pk)
    run = ProductionRun.objects.filter(date=day, product=product).first()
    saved = run is not None and not run.is_cancelled
    lines = services.recipe_lines(product, run)
    from .tariffs import last_contractors

    form = CalculationForm(
        request.POST or None,
        initial={"quantity": run.quantity if saved else None, "batch_quantity": run.batch_quantity if saved else None,
                 "contractor": (run.contractor_id if saved and run.contractor_id
                                else last_contractors().get(product.pk))},
    )  # fmt: skip
    formset = CalculationLineFormSet(
        request.POST or None,
        prefix="lines",
        product=product,
        initial=CalculationLineFormSet.initial_for(product, lines),
    )
    # A posted run is produced: it is shown here, and corrected on its batch page (batch_correct).
    posted = saved and run.is_posted
    can_edit = not posted and request.user.has_perms(
        ("production.add_productionrun", "production.change_productionrun")
    )
    can_change_recipe = request.user.has_perms(RECIPE_EDIT_PERMISSIONS)
    if not can_edit:  # read-only: the calculation is shown, not offered for editing
        for each in (form, *formset):
            for field in each.fields.values():
                field.disabled = True

    if request.method == "POST" and posted:
        messages.error(request, _("This production is posted: correct it on its batch page («Исправить расход»)."))
        return redirect("production:batch", pk=run.pk)
    from .tariffs import prices_on, product_services

    service_lines = product_services(product, run if saved else None)
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        post = "draft" not in request.POST
        # The product's services (Production › Services) go with the materials, at their own norm, no loss.
        bought = [services.CalculationLine(material=line.material, quantity_per_unit=line.quantity_per_unit,
                                           allowed_loss=Decimal(0)) for line in service_lines]  # fmt: skip
        run, recipe_updated = services.save_calculation(
            day,
            product,
            form.cleaned_data["quantity"],
            form.cleaned_data["batch_quantity"],
            formset.lines() + bought,
            user=request.user,
            update_recipe=can_change_recipe,
            post=post,
            contractor=form.cleaned_data.get("contractor"),
        )
        message = (
            _("Production posted: %(quantity)s units of %(product)s on %(date)s; stock updated.")
            if post
            else _(
                "Draft saved: %(quantity)s units of %(product)s on %(date)s; stock is not affected until it is posted."
            )
        )
        messages.success(request, message % {
            "quantity": f"{run.quantity:,}".replace(",", " "), "product": product.name,
            "date": day.strftime("%d.%m.%Y"),
        })  # fmt: skip
        if recipe_updated:
            messages.info(request, _("The recipe of %(product)s now has these norms for the next production.") % {
                "product": product.name})  # fmt: skip
        elif can_change_recipe:
            messages.info(request, _("A later production of this product exists, so its recipe was left as it is."))
        return redirect("production:calculation", date=day.isoformat(), product_pk=product.pk)

    materials = Material.objects.all()
    from finance_saber.reporting.expenses import Rates

    return render(
        request,
        "production/calculation.html",
        {
            "product": product,
            "date": day,
            "run": run if saved else None,
            "posted": posted,
            "form": form,
            "formset": formset,
            "can_edit": can_edit,
            "can_change_recipe": can_change_recipe,
            # For the live calculation: each material's kind and unit.
            "materials": {m.pk: {"kind": m.kind, "unit": m.unit} for m in materials},
            "service_lines": service_lines,
            "service_prices": prices_on(day, Rates().on(day)),
        },
    )


@require_POST
@permission(change="production.change_productionrun")
def run_delete(request, pk):
    """Delete a draft production (it never moved stock). Posted production is cancelled, not deleted."""
    run = get_object_or_404(ProductionRun.objects.select_related("product"), pk=pk)
    try:
        services.delete_draft(run)
    except ValueError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, _("Draft of %(product)s for %(date)s deleted.") % {
            "product": run.product.name, "date": run.date.strftime("%d.%m.%Y"),
        })  # fmt: skip
    return redirect(f"{reverse('production:daily')}?date={run.date.isoformat()}")


@permission(view="production.view_productionrun")
def journal(request):
    """A month of production as products × days, like the workbook's Warehouse sheet."""
    today = timezone.localdate()
    month = parse_date((request.GET.get("month") or "") + "-01") or today.replace(day=1)
    days = [month.replace(day=day) for day in range(1, calendar.monthrange(month.year, month.month)[1] + 1)]
    runs = ProductionRun.objects.posted().filter(date__year=month.year, date__month=month.month)
    grid: dict[int, dict[datetime.date, int]] = {}
    for run in runs:
        grid.setdefault(run.product_id, {})[run.date] = run.quantity
    products = Product.objects.filter(Q(is_active=True) | Q(pk__in=grid))
    rows = [
        {"product": product, "cells": [grid.get(product.pk, {}).get(day) for day in days],
         "total": sum(grid.get(product.pk, {}).values())}
        for product in products
    ]  # fmt: skip
    day_totals = [sum(row["cells"][index] or 0 for row in rows) for index in range(len(days))]
    previous_month = (month - datetime.timedelta(days=1)).replace(day=1)
    next_month = (month + datetime.timedelta(days=32)).replace(day=1)
    return render(
        request,
        "production/journal.html",
        {
            "month": month,
            "days": days,
            "today": today,
            "rows": rows,
            "day_totals": day_totals,
            "grand_total": sum(day_totals),
            "previous_month": previous_month,
            "next_month": next_month,
        },
    )


class StockListView(PermissionMixin, ListView):
    """Current stock of materials or products, with this month's movements, searchable and paginated."""

    paginate_by = PAGE_SIZE
    context_object_name = "items"

    def get_queryset(self):
        items = self.model.objects.filter(is_active=True)
        query = self.request.GET.get("q", "").strip()
        if query:
            items = items.filter(name__icontains=query)
        return items

    def month_totals(self, moves, field):
        """{item id: {kind: total}} for this month's movements."""
        today = timezone.localdate()
        rows = (
            moves.posted()
            .filter(date__year=today.year, date__month=today.month)
            .values(field, "kind")
            .annotate(total=Sum("quantity"))
        )
        totals = {}
        for row in rows:
            totals.setdefault(row[field], {})[row["kind"]] = row["total"]
        return totals


class MaterialStockView(StockListView):
    model = Material
    template_name = "production/material_stock.html"
    permission_required = "production.view_material"

    def get_queryset(self):
        # Raw materials, then packaging. Services (bottling, marking) are no stock: Production › Services.
        order = Case(When(kind=Material.Kind.RAW, then=0), default=1)
        return super().get_queryset().goods().order_by(order, "name")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        stock = material_stock()
        month = self.month_totals(MaterialMove.objects, "material_id")
        context["month_start"] = timezone.localdate().replace(day=1)
        transit = materials_in_transit()  # ordered, not received yet (Goods in transit)
        # What the stock is worth, in USD: for those who may see costs only.
        value = costing.stock_value_usd() if self.request.user.has_perm("production.view_costs") else None
        rows = []
        for material in context["items"]:
            totals = month.get(material.pk, {})
            amount = stock.get(material.pk, Decimal(0))
            rows.append({
                "material": material,
                "stock": amount,
                "received": totals.get(MaterialMove.Kind.RECEIPT, 0),
                "used": -(totals.get(MaterialMove.Kind.CONSUMPTION) or 0),
                "transit": transit.get(material.pk),
                # A service is no stock: done before its act arrives is normal, never "low".
                "low": material.kind != Material.Kind.SERVICE
                and (amount < 0 or bool(material.min_stock and amount < material.min_stock)),
                "value": value.by_material.get(material.pk) if value else None,
                "explain": value.explain(material.pk) if value else [],
                "unpriced": bool(value) and amount > 0 and value.by_material.get(material.pk) is None,
            })  # fmt: skip
        context["rows"] = rows
        context["today"] = timezone.localdate()
        context["stock_value"] = value
        # Every material below zero, by name — an inactive one or one the search hides included; a service is no stock.
        below = [pk for pk, amount in stock.items() if amount < 0]
        context["short"] = [
            (material, stock[material.pk])
            for material in Material.objects.filter(pk__in=below).exclude(kind=Material.Kind.SERVICE).order_by("name")
        ]
        context["short_count"] = len(context["short"])
        return context


@permission(view="production.view_material")
def overview(request):
    """Production's dashboard: output and plan, materials at risk, goods in transit and finished goods."""
    period = dashboard.period_from(request.GET)
    context = {"period": period, "presets": dashboard.PRESETS, **production_overview.build(request.user, period)}
    return render(request, "production/overview.html", context)


@permission(view=("production.view_material", "production.view_recipeline"))
def material_analysis(request):
    """Which products a material is enough for, and how many: by the recipes, from its stock or any amount."""
    form = MaterialAnalysisForm(request.GET or None)
    context = {"form": form}
    if form.is_valid():
        material = form.cleaned_data["material"]
        stock = material_stock().get(material.pk, Decimal(0))
        transit = materials_in_transit().get(material.pk)
        typed = form.cleaned_data["amount"]
        amount = typed if typed is not None else stock
        if form.cleaned_data["transit"] and transit:
            amount += transit["quantity"]
        context |= {
            "material": material,
            "stock": stock,
            "transit": transit,
            "amount": amount,
            "typed": typed is not None,
            "rows": capacity.capacity(material, amount, with_loss=form.cleaned_data["with_loss"]),
        }
    return render(request, "production/material_analysis.html", context)


class ProductStockView(StockListView):
    """Finished goods in stock and, for each, its batches with the date each is good until (its
    production date + the product's shelf life). ``?expiry=alerts`` (3 months or less left, or
    expired) or ``?expiry=expired`` keeps only the products that have such batches."""

    model = Product
    template_name = "production/product_stock.html"
    permission_required = "production.view_product"
    EXPIRY_FILTERS = ("alerts", "expired")

    def get(self, request, *args, **kwargs):
        # Below zero, what batches show left isn't real: batches only for products with stock.
        self.stock = product_stock()
        self.lots = {
            pk: lots for pk, lots in expiry.by_item(expiry.product_lots()).items() if self.stock.get(pk, 0) > 0
        }
        self.expiry_filter = request.GET.get("expiry") if request.GET.get("expiry") in self.EXPIRY_FILTERS else ""
        return super().get(request, *args, **kwargs)

    def flagged(self, lots) -> list:
        if self.expiry_filter == "expired":
            return [lot for lot in lots if lot.alert == "expired"]
        return [lot for lot in lots if lot.alert]

    def get_queryset(self):
        items = super().get_queryset()
        if self.expiry_filter:
            items = items.filter(pk__in=[pk for pk, lots in self.lots.items() if self.flagged(lots)])
        return items

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        month = self.month_totals(ProductMove.objects, "product_id")
        context["rows"] = []
        for product in context["items"]:
            lots = self.lots.get(product.pk, [])
            context["rows"].append({
                "product": product,
                "stock": self.stock.get(product.pk, Decimal(0)),
                "produced": month.get(product.pk, {}).get(ProductMove.Kind.OUTPUT, 0),
                # Shipped less what customers returned.
                "shipped": -(month.get(product.pk, {}).get(ProductMove.Kind.SHIPMENT) or 0)
                - (month.get(product.pk, {}).get(ProductMove.Kind.RETURN) or 0),
                "lots": lots,
                "first": lots[0] if lots else None,  # the batch that goes off first
            })  # fmt: skip
        every_lot = [lot for lots in self.lots.values() for lot in lots]
        context["expiry"] = {
            "filter": self.expiry_filter,
            "batches": len(every_lot),
            "alerts": sum(bool(lot.alert) for lot in every_lot),
            "expired": sum(lot.alert == "expired" for lot in every_lot),
            "no_shelf_life": sum(1 for lot in every_lot if lot.best_before is None),
        }
        return context


def move_form(request, form_class, title, success_url, success_message):
    """Receipt (+), write-off (−) or shipment (−): one movement entered by hand."""
    form = form_class(request.POST or None)
    if request.method == "POST" and form.is_valid():
        move = form.save(commit=False)
        move.quantity = form_class.sign * move.quantity
        move.kind = form_class.kind
        move.created_by = request.user
        move.save()
        messages.success(request, success_message)
        return redirect(success_url)
    return render(request, "production/move_form.html", {"form": form, "title": title, "back_url": success_url})


# --- Material receipts: documents from suppliers, like 1C's «Поступление» ---------------

DUPLICATE_NUMBER = _("This supplier's document № %(number)s is already entered.")


@permission(view="production.add_materialreceipt")
def material_receipt(request):
    """A new receipt: the supplier first, its invoice number and date, then any number of materials."""
    receipt = MaterialReceipt(created_by=request.user)
    form = MaterialReceiptForm(request.POST or None, instance=receipt)
    lines = ReceiptLineFormSet(request.POST or None, instance=receipt, prefix="lines")
    valid = request.method == "POST" and all([form.is_valid(), lines.is_valid()])
    if valid:  # a delivery can't be good only until before it arrived: a mistyped date
        for line in lines.forms:
            best_before = line.cleaned_data.get("best_before")
            if best_before and not line.cleaned_data.get("DELETE") and best_before < form.cleaned_data["date"]:
                line.add_error("best_before", _("Earlier than the receipt's date: check the date on the label."))
                valid = False
    if valid:
        try:
            with transaction.atomic():
                receipt = form.save()
                lines.instance = receipt
                lines.save()
                receipt.price_lines_as_invoiced()  # typed in its currency; UZS at its rate
                receipt.rebuild_moves()
        except IntegrityError:  # the same number was saved a moment ago, e.g. a double click
            form.add_error("number", DUPLICATE_NUMBER % {"number": receipt.number})
        else:
            messages.success(
                request,
                _("Receipt № %(number)s recorded: %(count)s materials.")
                % {"number": receipt.number, "count": receipt.lines.count()},
            )
            return redirect("production:receipt", pk=receipt.pk)
    units = {material.pk: material.unit for material in Material.objects.filter(is_active=True)}
    return render(request, "production/receipt_form.html", {"form": form, "lines": lines, "units": units})


@permission(view="production.view_materialreceipt", change="production.add_materialreceipt")
def receipts_import(request):
    """Load the month's local receipts from the journal kept from 1C («БАЛАНС» › «Местный»), with VAT and rate."""
    form = LocalReceiptsUploadForm(request.POST or None, request.FILES or None)
    result = None
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            result = local_receipts.load(data["file"], month=data["month"], user=request.user, dry_run=data["dry_run"])
        except HandbookError as error:
            form.add_error("file", str(error))
        else:
            if result.saved:
                messages.success(request, _("Receipts loaded: %(count)s new.") % {"count": len(result.created)})
    return render(request, "production/receipts_import.html", {"form": form, "result": result})


def filter_receipts(params):
    """The receipts journal's filters (supplier, material, dates, number, status), shared with its Excel file."""
    receipts = MaterialReceipt.objects.select_related("supplier", "created_by")
    if params.get("supplier", "").isdigit():
        receipts = receipts.filter(supplier_id=params["supplier"])
    if params.get("material", "").isdigit():
        receipts = receipts.filter(lines__material_id=params["material"]).distinct()
    date_from, date_to = parse_date(params.get("from") or ""), parse_date(params.get("to") or "")
    if date_from:
        receipts = receipts.filter(date__gte=date_from)
    if date_to:
        receipts = receipts.filter(date__lte=date_to)
    if number := params.get("q", "").strip():
        receipts = receipts.filter(number__contains=number.upper())  # numbers are kept in capitals
    if params.get("status") == "cancelled":
        receipts = receipts.filter(is_cancelled=True)
    elif params.get("status") != "all":
        receipts = receipts.posted()
    return receipts.order_by("-date", "-id")


@permission(view="production.view_materialreceipt")
def receipts(request):
    """Receipts journal: what came from which supplier and when, document by document."""
    lines = MaterialReceiptLine.objects.select_related("material")
    found = filter_receipts(request.GET).prefetch_related(Prefetch("lines", queryset=lines))
    page = Paginator(found, PAGE_SIZE).get_page(request.GET.get("page"))
    return render(
        request,
        "production/receipts.html",
        {
            "page_obj": page,
            "suppliers": Company.objects.filter(is_own=False).order_by("name"),
            "materials": Material.objects.all(),
        },
    )


@permission(view="production.view_materialreceipt")
def receipts_export(request):
    """The journal's lines (one row per material) as an .xlsx file, with the filters applied on the page."""
    lines = (
        MaterialReceiptLine.objects.filter(receipt__in=filter_receipts(request.GET))
        .select_related("receipt__supplier", "receipt__created_by", "material")
        .order_by("-receipt__date", "-receipt_id", "id")
    )
    rows = [
        [
            line.receipt.date,
            line.receipt.number,
            line.receipt.supplier.name,
            line.receipt.supplier.inn,
            line.material.name,
            line.material.unit,
            line.quantity,
            line.price,
            line.amount,
            str(_("Cancelled") if line.receipt.is_cancelled else _("Posted")),
            line.receipt.note,
            str(line.receipt.created_by or ""),
        ]
        for line in lines
    ]
    headers = [
        _("Date"), _("Registration number"), _("Supplier"), _("INN"), _("Material"), _("Unit"),
        _("Quantity"), _("Price"), _("Amount"), _("Status"), _("Note"), _("Author"),
    ]  # fmt: skip
    sheet = exports.Sheet(  # not lazy
        str(_("Material receipts")), [str(header) for header in headers], rows, money_columns=(7, 8)
    )
    return exports.xlsx_response(exports.dated_filename(_("Material receipts")), [sheet])


@permission(view="production.view_materialreceipt")
def receipt(request, pk):
    lines = MaterialReceiptLine.objects.select_related("material")
    receipts = MaterialReceipt.objects.select_related("supplier", "created_by")
    document = get_object_or_404(receipts.prefetch_related(Prefetch("lines", queryset=lines)), pk=pk)
    uses = traceability.lot_uses(document) if not document.is_cancelled else []
    for use in uses:
        use.batches = [(run, traceability.batch_code(run), quantity) for run, quantity in use.batches]
    months = [document.date] if document.in_foreign_currency and not document.is_cancelled else []
    rule_costs = [cost for cost in landed.rule_costs(months) if document in cost.receipts]
    costs = [*rule_costs, *document.landed_costs.select_related("company").order_by("date", "pk")]
    allocation = landed.allocate(document.landed_costs.all(), months=months) if costs else None
    extras = {line.pk: allocation.extra(line.pk) for line in document.lines.all()} if allocation else {}
    for line in document.lines.all():
        line.extra = extras.get(line.pk, 0)
        line.landed_total = line.amount + line.extra
        line.landed_price = line.landed_total / line.quantity if line.quantity else None
    return render(request, "production/receipt_detail.html", {
        "receipt": document, "uses": uses, "costs": costs, "extras_total": sum(extras.values(), Decimal(0)),
    })  # fmt: skip


# --- Landed costs of imports (landed.py) ---------------------------------------------------------------------


def _landed_data(receipts) -> dict:
    """What the page's live preview needs: each receipt's lines (value and USD) and the USD rates by day."""
    from finance_saber.cashbook.models import ExchangeRate

    rates = landed.Rates()
    lines = MaterialReceiptLine.objects.filter(receipt__in=receipts).select_related("receipt", "material")
    data = {"receipts": {}, "rates": [[f"{day:%Y-%m-%d}", float(rate)] for day, rate in
                                      ExchangeRate.objects.order_by("date").values_list("date", "rate")],
            "kinds": dict(LandedCost.Kind.choices), "byQuantity": sorted(QUANTITY_BASED),
            "vat": LandedCost.Kind.IMPORT_VAT}  # fmt: skip
    for line in lines:
        usd = landed.line_usd(line, rates)
        data["receipts"].setdefault(str(line.receipt_id), []).append({
            "material": line.material.name, "unit": line.material.unit, "quantity": float(line.quantity),
            "value": float(line.amount), "usd": float(usd) if usd is not None else None,
        })  # fmt: skip
    return data


@permission(view="production.view_materialreceipt", change="production.add_materialreceipt")
def landed_cost(request, pk=None):
    """Costs of bringing imported materials in, typed at once for the deliveries they belong to (or one, edited).

    The receipts are chosen once; each cost row (transport, ГТД fee, broker…) is shared out among their lines, by
    value or by quantity. The page shows, as it is typed, what each material gets and what one unit comes to.
    """
    cost = get_object_or_404(LandedCost.objects.prefetch_related("receipts"), pk=pk) if pk else None
    chosen = list(cost.receipts.values_list("pk", flat=True)) if cost else []
    if not cost and request.GET.get("receipt", "").isdigit():
        chosen = [int(request.GET["receipt"])]
    if cost:
        header_initial = {"date": cost.date, "rate": cost.rate, "gtd_number": cost.gtd_number,
                          "gtd_date": cost.gtd_date, "receipts": chosen}  # fmt: skip
        rows_initial = [{"kind": cost.kind, "amount": cost.amount, "currency": cost.currency, "basis": cost.basis,
                         "company": cost.company_id, "note": cost.note}]  # fmt: skip
    else:
        header_initial, rows_initial = {"receipts": chosen}, []
    header = LandedHeaderForm(request.POST or None, initial=header_initial, chosen=chosen, prefix="head")
    Rows = forms_module.landed_rows(0 if cost else 6)
    rows = Rows(
        request.POST or None,
        initial=rows_initial,
        prefix="rows",
        form_kwargs={"automatic": forms_module.automatic_kinds()},
    )
    if request.method == "POST" and header.is_valid() and rows.is_valid():
        common = header.cleaned_data
        filled = [form.cleaned_data for form in rows.forms if form.cleaned_data.get("kind")]
        with transaction.atomic():
            saved = []
            for index, row in enumerate(filled):
                item = cost if cost and index == 0 else LandedCost(created_by=request.user)
                item.date, item.gtd_number, item.gtd_date = common["date"], common["gtd_number"], common["gtd_date"]
                item.kind, item.amount, item.currency = row["kind"], row["amount"], row["currency"]
                item.rate = common["rate"] if row["currency"] == "USD" else None
                item.basis, item.company, item.note = row["basis"], row["company"], row["note"]
                item.save()
                item.receipts.set(common["receipts"])
                saved.append(item)
        messages.success(request, _("Saved: %(count)s costs.") % {"count": len(saved)})
        back = request.GET.get("next", "")
        if back.startswith("/") and not back.startswith("//"):
            return redirect(back)
        if len(common["receipts"]) == 1:
            return redirect("production:receipt", pk=common["receipts"][0].pk)
        return redirect(f"{reverse('production:landed')}?month={common['date']:%Y-%m}")
    receipts = list(header.fields["receipts"].queryset)
    lines = {}
    for line in MaterialReceiptLine.objects.filter(receipt__in=receipts).select_related("material"):
        lines.setdefault(line.receipt_id, []).append(line)
    with_costs = set(LandedCost.receipts.through.objects.values_list("materialreceipt_id", flat=True))
    by_pk = {receipt.pk: receipt for receipt in receipts}
    picks = []
    suppliers = {}  # pk: [name, imports?]
    for choice in header["receipts"]:
        receipt = by_pk[int(str(choice.data["value"]))]
        receipt_lines = lines.get(receipt.pk, [])
        foreign = receipt.in_foreign_currency
        total = sum((line.currency_amount if foreign else line.amount for line in receipt_lines), Decimal(0))
        picks.append({"choice": choice, "receipt": receipt, "lines": receipt_lines, "total": total,
                      "currency": receipt.currency if foreign else "UZS"})  # fmt: skip
        entry = suppliers.setdefault(receipt.supplier_id, [receipt.supplier.name, False])
        entry[1] = entry[1] or foreign or receipt.pk in with_costs
    # Import suppliers (an invoice in a foreign currency, or costs already) first; the local ones after.
    by_name = sorted(suppliers.items(), key=lambda item: item[1][0].lower())
    import_suppliers = [(pk, name) for pk, (name, imports) in by_name if imports]
    local_suppliers = [(pk, name) for pk, (name, imports) in by_name if not imports]
    picked = [by_pk[pk].supplier_id for pk in chosen if pk in by_pk]
    if request.method == "POST":
        picked = [receipt.supplier_id for receipt in by_pk.values() if str(receipt.pk) in request.POST.getlist(
            "head-receipts")] or picked  # fmt: skip
    current_supplier = picked[0] if picked else (import_suppliers[0][0] if import_suppliers else "")
    return render(request, "production/landed_cost.html", {
        "header": header, "rows": rows, "cost": cost, "picks": picks, "current_supplier": current_supplier,
        "rules": LandedRule.objects.filter(is_active=True).select_related("line"),
        "import_suppliers": import_suppliers, "local_suppliers": local_suppliers,
        "companies": Company.objects.filter(is_own=False).order_by("name").values_list("pk", "name"),
        "landed_data": _landed_data(receipts),
    })  # fmt: skip


@require_POST
@permission(view="production.view_materialreceipt", change="production.add_materialreceipt")
def landed_cost_delete(request, pk):
    cost = get_object_or_404(LandedCost, pk=pk)
    receipt = cost.receipts.first()
    cost.delete()
    messages.success(request, _("Deleted."))
    return redirect("production:receipt", pk=receipt.pk) if receipt else redirect("production:landed")


@permission(view="production.view_materialreceipt", change="production.add_materialreceipt")
def landed_import(request):
    """Load a month of imports from the «Импорт» sheet: receipts in USD, landed costs and the ГТД."""
    form = ImportSheetUploadForm(request.POST or None, request.FILES or None,
                                 initial={"month": request.GET.get("month") or None})  # fmt: skip
    result = rows = None
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            result = import_sheet.load(data["file"], data["month"], request.user, data["dry_run"])
        except HandbookError as error:
            form.add_error("file", str(error))
        else:
            if result.saved:
                messages.success(request, _("Imports loaded: %(count)s receipts.") % {"count": len(result.receipts)})
                # Each loaded material beside what the sheet says one unit came to («С/С»).
                sheet_unit = {line.material.pk: line.sheet_unit for line in result.lines if line.material}
                imported = {receipt.pk for receipt in result.receipts}
                rows = [(row, sheet_unit.get(row.line.material_id)) for row in landed.report(result.month).rows
                        if row.line.receipt_id in imported]  # fmt: skip
    return render(request, "production/landed_import.html", {"form": form, "result": result, "rows": rows})


@permission(view="production.view_materialreceipt")
def landed_report(request):
    """«Себестоимость импорта»: each imported delivery of the month, its invoice and its part of every cost, and
    what one unit came to — as the «Импорт» sheet."""
    month = parse_date((request.GET.get("month") or "") + "-01") or timezone.localdate().replace(day=1)
    supplier = int(request.GET["supplier"]) if request.GET.get("supplier", "").isdigit() else None
    found = landed.report(month, supplier, request.GET.get("gtd", "").strip())
    if request.GET.get("export") == "xlsx":
        kinds = dict(LandedCost.Kind.choices)
        headers = [_("Date"), _("Receipt"), _("Supplier"), _("Material"), _("Unit"), _("Quantity"),
                   _("Invoice price, USD"), _("Invoice, USD"), *[kinds[kind] for kind in found.kinds],
                   _("Total, USD"), _("Per unit, USD"), _("Total, UZS"), _("Per unit, UZS")]  # fmt: skip
        rows = [[row.line.receipt.date, row.line.receipt.number, row.line.receipt.supplier.name, row.line.material.name,
                 row.line.material.unit, row.line.quantity, row.invoice_price_usd, row.invoice_usd,
                 *[row.costs_usd.get(kind, 0) for kind in found.kinds], row.total_usd, row.unit_usd, row.total_uzs,
                 row.unit_uzs] for row in found.rows]  # fmt: skip
        money = tuple(range(6, len(headers)))
        sheet = exports.Sheet(str(_("Landed cost of imports")), [str(header) for header in headers], rows, money)
        return exports.xlsx_response(exports.dated_filename(_("Landed cost of imports")), [sheet])
    previous = (month - datetime.timedelta(days=1)).replace(day=1)
    following = (month + datetime.timedelta(days=32)).replace(day=1)
    suppliers = Company.objects.filter(material_receipts__isnull=False).distinct().order_by("name")
    return render(request, "production/landed_report.html", {
        "report": found, "month": month, "previous_month": previous, "next_month": following,
        "suppliers": suppliers, "kind_labels": dict(LandedCost.Kind.choices),
    })  # fmt: skip


# --- Batch traceability: which deliveries went into which batch (see traceability.py) ---------


def filter_batches(params):
    """The batches list's filters, shared with its Excel register.

    Product, dates and batch code narrow the runs directly; a material keeps the batches made
    with it; a supplier or a receipt keeps the batches whose materials came from its deliveries
    (forward tracing, first in, first out).
    """
    runs = ProductionRun.objects.posted().filter(quantity__gt=0).select_related("product", "created_by")
    if params.get("product", "").isdigit():
        runs = runs.filter(product_id=params["product"])
    date_from, date_to = parse_date(params.get("from") or ""), parse_date(params.get("to") or "")
    if date_from:
        runs = runs.filter(date__gte=date_from)
    if date_to:
        runs = runs.filter(date__lte=date_to)
    if code := params.get("code", "").strip():
        parsed = traceability.parse_batch_code(code)
        runs = runs.filter(date=parsed[0], product_id=parsed[1]) if parsed else runs.none()
    if params.get("material", "").isdigit():
        runs = runs.filter(lines__material_id=params["material"]).distinct()
    receipts = MaterialReceipt.objects.posted()
    if params.get("receipt", "").isdigit():
        receipts = receipts.filter(pk=params["receipt"])
    elif params.get("supplier", "").isdigit():
        receipts = receipts.filter(supplier_id=params["supplier"])
    else:
        receipts = None
    if receipts is not None:
        runs = runs.filter(pk__in=traceability.runs_using(receipts))
    return runs.order_by("-date", "product__position", "id")


@permission(view="production.view_productionrun")
def batches(request):
    """Production batches: each product's run of a day, with its code, to trace from or to."""
    page = Paginator(filter_batches(request.GET), PAGE_SIZE).get_page(request.GET.get("page"))
    for run in page:
        run.code = traceability.batch_code(run)
    receipt_pk = request.GET.get("receipt", "")
    receipt = (
        MaterialReceipt.objects.select_related("supplier").filter(pk=receipt_pk).first()
        if receipt_pk.isdigit()
        else None
    )
    suppliers = Company.objects.filter(is_own=False, material_receipts__isnull=False).distinct().order_by("name")
    return render(
        request,
        "production/batches.html",
        {
            "page_obj": page,
            "products": Product.objects.all(),
            "materials": Material.objects.all(),
            "suppliers": suppliers,
            "receipt": receipt,  # forward tracing from one delivery
        },
    )


@permission(view="production.view_productionrun")
def batch(request, pk):
    """One batch: what it was made of, as recorded that day, and the deliveries each material came from."""
    run = get_object_or_404(ProductionRun.objects.select_related("product", "created_by"), pk=pk)
    # What the batch cost, for those who may see costs (production/costing.py).
    cost = costing.batch_costs([run]).get(run.pk) if request.user.has_perm("production.view_costs") else None
    return render(
        request,
        "production/batch_detail.html",
        {
            "run": run,
            "code": traceability.batch_code(run),
            "materials": traceability.batch_materials(run),
            "shipping": traceability.batch_destinations(run),
            "cost": cost,
        },
    )


CORRECT_BATCH = ("production.view_productionrun", "production.correct_batch")


@permission(view=CORRECT_BATCH)
def batch_correct(request, pk):
    """Correct what a produced batch used: each material's written-off quantity, a missing one, a wrong one.

    Only this batch changes, and its stock movements with it: not the product's recipe, nor other
    batches. Its norms stay as recorded; the typed figures become its actual use. Who changed what
    is in the action log; the reason is also kept with the batch. A closed period can't change.
    """
    run = get_object_or_404(ProductionRun.objects.select_related("product"), pk=pk)
    if run.is_cancelled or run.is_draft:
        messages.error(request, _("Only a posted batch is corrected here; a draft is changed on its calculation."))
        return redirect("production:batch", pk=run.pk)
    form = BatchCorrectionForm(
        request.POST or None, initial={"quantity": run.quantity, "batch_quantity": run.batch_quantity}
    )
    closed = periods.is_closed(run.date)
    lines = BatchCorrectionFormSet(
        request.POST or None, instance=run, prefix="lines", queryset=run.lines.select_related("material")
    )
    cancelling = request.method == "POST" and request.POST.get("cancel") == "on"
    if request.method == "POST" and closed:
        messages.error(request, periods.message(periods.closed_until()))
        return redirect("production:batch", pk=run.pk)
    if request.method == "POST" and form.is_valid() and cancelling:
        with transaction.atomic():
            run.status = ProductionRun.Status.CANCELLED
            run.note = _stamped(run.note, _("Cancelled"), request.user, form.cleaned_data["reason"])
            run.save(update_fields=["status", "note", "updated_at"])
            run.rebuild_moves()
        messages.success(request, _("The batch is cancelled; its materials are back in stock."))
        return redirect("production:batch", pk=run.pk)
    if request.method == "POST" and form.is_valid() and lines.is_valid():
        with transaction.atomic():
            quantity, brewed = form.cleaned_data["quantity"], form.cleaned_data["batch_quantity"]
            run.quantity = quantity
            run.batch_quantity = brewed if brewed and brewed != quantity else None
            position = max((line.position for line in run.lines.all()), default=0)
            for line_form in lines.forms:
                if lines._should_delete_form(line_form):
                    if line_form.instance.pk:
                        line_form.instance.delete()
                    continue
                written_off = line_form.cleaned_data.get("written_off")
                if written_off is None or not line_form.cleaned_data.get("material"):
                    continue
                line = line_form.instance
                if not line.pk:  # a material the recipe didn't have: no norm, only what was used
                    position += 1
                    line.run, line.material = run, line_form.cleaned_data["material"]
                    line.quantity_per_unit, line.position = Decimal(0), position
                used = written_off - line.defect
                # Only a figure that differs from the norm is kept as typed: the rest stay "by the norm".
                line.used = None if line.pk and used == line.norm_use(run) else used
                line.save()
            run.note = _stamped(run.note, _("Corrected"), request.user, form.cleaned_data["reason"])
            run.save(update_fields=["quantity", "batch_quantity", "note", "updated_at"])
            run.rebuild_moves()
        messages.success(request, _("The batch's materials are corrected; stock and cost follow."))
        return redirect("production:batch", pk=run.pk)
    units = {material.pk: material.unit for material in Material.objects.all()}
    return render(
        request,
        "production/batch_correct.html",
        {
            "run": run, "code": traceability.batch_code(run), "form": form, "lines": lines, "units": units,
            "closed": closed, "closed_until": periods.closed_until() if closed else None,
        },
    )  # fmt: skip


def _stamped(note: str, what: str, user, reason: str) -> str:
    """The batch's note with this correction added: what, when, who and why (newest last, 255 at most)."""
    stamp = _("%(what)s %(date)s by %(user)s: %(reason)s") % {
        "what": what, "date": timezone.localdate().strftime("%d.%m.%Y"), "user": user.get_username(), "reason": reason,
    }  # fmt: skip
    return f"{note} · {stamp}"[-255:] if note else stamp[:255]


@permission(view="production.view_productionrun")
def batches_export(request):
    """The traceability register: one row per batch, material and delivery, with the page's filters."""
    rows = []
    for row in traceability.register_rows(filter_batches(request.GET)):
        run, line, piece = row["run"], row["line"], row["piece"]
        lot = piece.lot if piece else None
        if piece is None:
            source = str(_("Not tracked (history imported before stock was kept)")) if not run.affects_stock else ""
        elif lot is None:
            source = str(_("More than the recorded stock"))
        else:
            source = lot.label
        rows.append(
            [
                traceability.batch_code(run), run.date, run.product.name, run.quantity, line.material.name,
                line.material.unit, line.consumed, piece.quantity if piece else None, source,
                lot.supplier.name if lot and lot.supplier else "", lot.supplier.inn if lot and lot.supplier else "",
                lot.date if lot else None,
            ]
        )  # fmt: skip
    headers = [
        _("Batch"), _("Production date"), _("Product"), _("Units"), _("Material"), _("Unit"), _("Used"),
        _("From this delivery"), _("Delivery"), _("Supplier"), _("INN"), _("Delivery date"),
    ]  # fmt: skip
    sheet = exports.Sheet(str(_("Batch traceability")), [str(header) for header in headers], rows)
    return exports.xlsx_response(exports.dated_filename(_("Batch traceability")), [sheet])


@require_POST
@permission(change="production.change_materialreceipt")
def receipt_cancel(request, pk):
    """Cancel a receipt (its materials leave stock) or restore it. A wrong receipt is cancelled, then entered again."""
    document = get_object_or_404(MaterialReceipt, pk=pk)
    restoring = document.is_cancelled
    same_number = MaterialReceipt.objects.posted().filter(supplier=document.supplier_id, number=document.number)
    if restoring and same_number.exists():
        messages.error(request, DUPLICATE_NUMBER % {"number": document.number})
        return redirect("production:receipt", pk=document.pk)
    with transaction.atomic():
        document.is_cancelled = not restoring
        document.save(update_fields=["is_cancelled"])
        document.rebuild_moves()
        if document.order:  # what has arrived of its supplier order changed
            document.order.refresh_status()
    messages.success(request, _("Receipt restored.") if restoring else _("Receipt cancelled."))
    return redirect("production:receipt", pk=document.pk)


@permission(view="production.add_materialmove")
def material_write_off(request):
    return move_form(
        request, MaterialWriteOffForm, _("Material write-off"), reverse("production:materials"),
        _("Write-off recorded."),
    )  # fmt: skip


@permission(view="production.add_productshipment")
def shipment(request):
    """A new shipment: the customer first, then its products and quantities (and the waybill number).

    If a product would go below zero in stock, the page says so first; the user then
    corrects or ships anyway (stock not yet posted, for example).
    """
    document = ProductShipment(created_by=request.user)
    form = ShipmentForm(request.POST or None, instance=document)
    lines = ShipmentLineFormSet(request.POST or None, instance=document, prefix="lines")
    short = []
    if request.method == "POST" and all([form.is_valid(), lines.is_valid()]):
        stock = product_stock()
        short = [
            (product, quantity, stock.get(product.pk, 0))
            for product, quantity in lines.items().items()
            if quantity > stock.get(product.pk, 0) and not form.cleaned_data["is_return"]  # a return brings goods in
        ]
        if not short or "confirm" in request.POST:
            try:
                with transaction.atomic():
                    document = form.save()
                    document.assign_number()
                    lines.instance = document
                    lines.save()
                    document.rebuild_moves()
            except IntegrityError:  # the same number was saved a moment ago, e.g. a double click
                form.add_error("number", _("Waybill № %(number)s is already used.") % {"number": document.number})
            else:
                messages.success(
                    request,
                    _("Shipment № %(number)s to %(customer)s recorded: %(count)s products.")
                    % {"number": document.number, "customer": document.customer.name, "count": document.lines.count()},
                )
                return redirect("production:shipment_detail", pk=document.pk)
        else:
            messages.warning(
                request, _("Some products would go below zero in stock. Check them, then ship anyway or correct.")
            )
    return render(request, "production/shipment_form.html", {"form": form, "lines": lines, "short": short})


def filter_shipments(params):
    """The shipments journal's filters (customer, product, dates, number, status), shared with its Excel file."""
    shipments = ProductShipment.objects.select_related("customer", "created_by")
    if params.get("customer", "").isdigit():
        shipments = shipments.filter(customer_id=params["customer"])
    if params.get("product", "").isdigit():
        shipments = shipments.filter(lines__product_id=params["product"]).distinct()
    date_from, date_to = parse_date(params.get("from") or ""), parse_date(params.get("to") or "")
    if date_from:
        shipments = shipments.filter(date__gte=date_from)
    if date_to:
        shipments = shipments.filter(date__lte=date_to)
    if number := params.get("q", "").strip():
        shipments = shipments.filter(number__contains=number.upper())  # numbers are kept in capitals
    if params.get("status") == "cancelled":
        shipments = shipments.filter(is_cancelled=True)
    elif params.get("status") != "all":
        shipments = shipments.posted()
    return shipments.order_by("-date", "-id")


@permission(view="production.view_productshipment")
def shipments(request):
    """Shipments journal: what each customer got, and when, document by document, with totals per product."""
    found = filter_shipments(request.GET)
    lines = ProductShipmentLine.objects.select_related("product")
    page = Paginator(found.prefetch_related(Prefetch("lines", queryset=lines)), PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    totals = (
        ProductShipmentLine.objects.filter(shipment__in=found, shipment__is_return=False)
        .values("product__name")
        .annotate(units=Sum("quantity"), amount=Sum("amount"))
        .order_by("product__name")
    )
    return render(
        request,
        "production/shipments.html",
        {
            "page_obj": page,
            "totals": totals,
            "customers": Company.objects.filter(is_own=False).order_by("name"),
            "products": Product.objects.all(),
            # A SmartUp report read but not loaded yet (shipments_import_review): nothing left stock.
            "pending_import": request.session.get(IMPORT_SESSION_KEY),
        },
    )


@permission(view="production.view_productshipment")
def shipments_export(request):
    """The journal's lines (one row per product) as an .xlsx file, with the filters applied on the page."""
    lines = (
        ProductShipmentLine.objects.filter(shipment__in=filter_shipments(request.GET))
        .select_related("shipment__customer", "shipment__created_by", "product")
        .order_by("-shipment__date", "-shipment_id", "id")
    )
    rows = [
        [
            line.shipment.date, line.shipment.number, line.shipment.customer.name, line.shipment.customer.inn,
            str(_("Return") if line.shipment.is_return else _("Shipment")), line.shipment.channel,
            line.product.name, line.quantity, line.price, line.amount,
            str(_("Cancelled") if line.shipment.is_cancelled else _("Posted")),
            line.shipment.note, str(line.shipment.created_by or ""),
        ]
        for line in lines
    ]  # fmt: skip
    headers = [
        _("Date"), _("Waybill number"), _("Customer"), _("INN"), _("Type"), _("Project"), _("Product"), _("Units"),
        _("Price"), _("Amount"), _("Status"), _("Note"), _("Author"),
    ]  # fmt: skip
    sheet = exports.Sheet(str(_("Shipments")), [str(header) for header in headers], rows, money_columns=(8, 9))
    return exports.xlsx_response(exports.dated_filename(_("Shipments")), [sheet])


@permission(view="production.view_productshipment")
def shipment_detail(request, pk):
    """One shipment, and the batches each of its products came from (oldest stock shipped first)."""
    lines = ProductShipmentLine.objects.select_related("product")
    document = get_object_or_404(
        ProductShipment.objects.select_related("customer", "created_by").prefetch_related(
            Prefetch("lines", queryset=lines)
        ),
        pk=pk,
    )
    batches = {} if document.is_return else traceability.shipment_batches(document)
    rows = [(line, batches.get(line.pk, [])) for line in document.lines.all()]
    units = sum(line.quantity for line in document.lines.all())
    return render(request, "production/shipment_detail.html", {"shipment": document, "rows": rows, "units": units})


@require_POST
@permission(change="production.change_productshipment")
def shipment_cancel(request, pk):
    """Cancel a shipment (its goods return to stock) or restore it. A wrong one is cancelled, then entered again."""
    document = get_object_or_404(ProductShipment, pk=pk)
    restoring = document.is_cancelled
    if restoring and ProductShipment.objects.posted().filter(number=document.number).exists():
        messages.error(request, _("Waybill № %(number)s is already used.") % {"number": document.number})
        return redirect("production:shipment_detail", pk=document.pk)
    with transaction.atomic():
        document.is_cancelled = not restoring
        document.save(update_fields=["is_cancelled"])
        document.rebuild_moves()
    messages.success(request, _("Shipment restored.") if restoring else _("Shipment cancelled."))
    return redirect("production:shipment_detail", pk=document.pk)


# --- Shipments from SmartUp's sales report (shipment_import.py) ---------------------------

IMPORT_SESSION_KEY = "shipment_import"


@permission(view="production.add_productshipment", change="production.add_productshipment")
def shipments_import(request):
    """Upload SmartUp's sales report; it is read and kept for the review page, nothing is saved yet."""
    if request.method == "POST":
        upload = request.FILES.get("file")
        if upload is None or not upload.name.lower().endswith(".xlsx"):
            messages.error(request, _("Choose the report as an .xlsx file."))
        elif upload.size > MAX_WORKBOOK_SIZE:
            messages.error(request, _("The file is too large (over 20 MB)."))
        else:
            try:
                report = shipment_import.read_report(upload)
            except shipment_import.ReportError as error:
                messages.error(request, str(error))
            else:
                request.session[IMPORT_SESSION_KEY] = {
                    "file": upload.name,
                    "title": report.title,
                    "rows": [row.to_json() for row in report.rows],
                    "errors": report.errors,
                }
                return redirect("production:shipments_import_review")
    return render(request, "production/shipment_import.html", {"step": "upload"})


@permission(view="production.add_productshipment", change="production.add_productshipment")
def shipments_import_review(request):
    """Match the report's unknown products and customers, see the documents it makes, then load them."""
    data = request.session.get(IMPORT_SESSION_KEY)
    if data is None:
        return redirect("production:shipments_import")
    rows = [shipment_import.ReportRow.from_json(row) for row in data["rows"]]
    matching = shipment_import.match(rows)

    if request.method == "POST":
        if "discard" in request.POST:
            del request.session[IMPORT_SESSION_KEY]
            return redirect("production:shipments")
        if "match" in request.POST:
            if _remember_matches(request, matching):
                messages.success(request, _("Names matched; the next report will be matched by itself."))
            return redirect("production:shipments_import_review")
        if "load" in request.POST and matching.complete:
            cancel_gone = "cancel_gone" in request.POST
            the_plan = shipment_import.plan(rows, matching, data.get("title"))
            shipment_import.load(the_plan, user=request.user, cancel_gone=cancel_gone)
            del request.session[IMPORT_SESSION_KEY]
            messages.success(
                request,
                _("Report loaded: %(new)s new documents, %(changed)s updated, %(same)s unchanged.")
                % {"new": the_plan.count("new"), "changed": the_plan.count("changed"), "same": the_plan.count("same")},
            )
            if cancel_gone and the_plan.gone:
                messages.info(request, _("%(count)s documents SmartUp no longer has were cancelled.") % {
                    "count": len(the_plan.gone)})  # fmt: skip
            dates = [document.date for document in the_plan.documents]
            query = f"?from={min(dates).isoformat()}&to={max(dates).isoformat()}" if dates else ""
            return redirect(reverse("production:shipments") + query)

    context = {"step": "review", "data": data, "matching": matching, "rows": len(rows)}
    if matching.complete:
        the_plan = shipment_import.plan(rows, matching, data.get("title"))
        stock, change = product_stock(), the_plan.stock_change()
        products = Product.objects.in_bulk(change)
        shipped = [document for document in the_plan.documents if not document.is_return]
        returned = [document for document in the_plan.documents if document.is_return]
        context |= {
            "plan": the_plan,
            "documents": the_plan.documents,
            "counts": {status: the_plan.count(status) for status in ("new", "changed", "same", "cancelled")}
            | {"gone": len(the_plan.gone)},
            "totals": {
                "shipped_units": sum(document.quantity for document in shipped),
                "shipped_amount": sum((document.amount for document in shipped), Decimal(0)),
                "returned_units": sum(document.quantity for document in returned),
                "returned_amount": sum((document.amount for document in returned), Decimal(0)),
            },
            "short": [
                (products[pk], units, stock.get(pk, 0), stock.get(pk, 0) - units)
                for pk, units in sorted(change.items(), key=lambda item: products[item[0]].name)
                if units > 0 and stock.get(pk, 0) - units < 0
            ],
        }
    else:
        context |= {
            "products": Product.objects.all(),
            "companies": Company.objects.select_related("parent").order_by("name"),
        }
    return render(request, "production/shipment_import.html", context)


def _remember_matches(request, matching) -> bool:
    """Save the names matched on the review page; False (and an error message) if one was left unmatched."""
    products = Product.objects.in_bulk()
    companies = Company.objects.in_bulk()
    choices = []
    for index, name in enumerate(matching.unknown_products):
        value = request.POST.get(f"product-{index}", "")
        if value == "skip":
            choices.append((shipment_import.remember_product, name, None))
        elif value.isdigit() and int(value) in products:
            choices.append((shipment_import.remember_product, name, products[int(value)]))
    for index, name in enumerate(matching.unknown_customers):
        value = request.POST.get(f"customer-{index}", "")
        if value == "new":
            choices.append((shipment_import.remember_customer, name, None))
        elif value.isdigit() and int(value) in companies:
            choices.append((shipment_import.remember_customer, name, companies[int(value)]))
    if len(choices) < len(matching.unknown_products) + len(matching.unknown_customers):
        messages.error(request, _("Choose a match for every name, then save."))
        return False
    with transaction.atomic():
        for remember, name, target in choices:
            remember(name, target)
    return True


def stock_count(request, kind):
    """Record a stock count for a material or a product; the books are corrected to it."""
    model, back = (Material, "production:materials") if kind == "material" else (Product, "production:products")
    if not request.user.has_perm(f"production.add_{model._meta.model_name}move"):
        raise PermissionDenied
    form = StockCountForm(request.POST or None, model=model, initial={"item": request.GET.get("item")})
    if request.method == "POST" and form.is_valid():
        move = services.count_stock(
            form.cleaned_data["item"],
            form.cleaned_data["counted"],
            form.cleaned_data["date"],
            note=form.cleaned_data["note"],
            user=request.user,
        )
        messages.success(request, _("Stock count recorded: correction %(difference)s.") % {"difference": move.quantity})
        return redirect(back)
    return render(
        request, "production/move_form.html", {"form": form, "title": _("Stock count"), "back_url": reverse(back)}
    )


OPENING_EDIT = ("production.add_productmove", "production.change_productmove")


@permission(view="production.view_product", change=OPENING_EDIT)
def product_opening(request):
    """Finished goods' opening balance: what was in stock before shipments and production were recorded.

    Dated before the first movement, so the history is right too (no stock below zero in the
    past). Typically nobody knows that day's figures, but everyone can count the shelf today:
    then the opening is today's count minus what the books say now (without the opening).
    """
    openings = services.product_openings()
    stock = product_stock()
    # What the books say without the opening: today's count minus this is the opening.
    books = {
        pk: stock.get(pk, 0) - (openings[pk].quantity if pk in openings else 0) for pk in set(stock) | set(openings)
    }
    products = Product.objects.filter(Q(is_active=True) | Q(pk__in=list(stock)))
    first = next(iter(openings.values()), None)
    initial = {"date": first.date if first else services.default_opening_date()}
    initial |= {f"opening_{pk}": int(move.quantity) for pk, move in openings.items()}
    form = ProductOpeningForm(request.POST or None, products=products, books=books, initial=initial)
    can_edit = request.user.has_perms(OPENING_EDIT)
    if not can_edit:
        for field in form.fields.values():
            field.disabled = True
    if request.method == "POST" and form.is_valid():
        changed = services.set_product_openings(form.cleaned_data["date"], form.quantities(), user=request.user)
        if request.user.has_perm("production.view_costs"):  # the cost column is shown only to them
            for product, cost in form.costs().items():
                if product.opening_cost != cost:
                    product.opening_cost = cost
                    product.save(update_fields=["opening_cost"])
        messages.success(request, _("Opening balance saved: %(count)s products changed.") % {"count": changed})
        return redirect("production:products")
    return render(
        request,
        "production/product_opening.html",
        {
            "form": form,
            "can_edit": can_edit,
            "negative": sum(1 for value in books.values() if value < 0),
            "show_cost": request.user.has_perm("production.view_costs"),
        },
    )


class RecipeListView(PermissionMixin, TemplateView):
    """Products with their recipe size and how many units current stock allows."""

    template_name = "production/recipe_list.html"
    permission_required = "production.view_recipeline"

    def get_context_data(self, **kwargs):
        products = Product.objects.prefetch_related("recipe")
        possible = services.units_possible(products)
        return super().get_context_data(
            rows=[{"product": product, "possible": possible[product.pk]} for product in products],
            can_load=self.request.user.has_perms(RECIPE_IMPORT_PERMISSIONS),
            can_delete=self.request.user.has_perm("production.delete_product"),
            **kwargs,
        )


RECIPE_EDIT_PERMISSIONS = (
    "production.change_product",
    "production.add_recipeline",
    "production.change_recipeline",
    "production.delete_recipeline",
)


@permission(view="production.view_recipeline", change=RECIPE_EDIT_PERMISSIONS)
def recipe_edit(request, pk):
    """A product and its recipe (norm per unit for each material)."""
    product = get_object_or_404(Product, pk=pk)
    lines = Prefetch("recipe", queryset=product.recipe.select_related("material"))
    product = Product.objects.prefetch_related(lines).get(pk=pk)
    form = ProductForm(request.POST or None, instance=product)
    # Services (bottling, marking) are ticked per product in Production › Services, not typed here.
    goods = product.recipe.exclude(material__kind=Material.Kind.SERVICE).select_related("material")
    formset = RecipeFormSet(request.POST or None, instance=product, queryset=goods)
    can_edit = request.user.has_perms(RECIPE_EDIT_PERMISSIONS)
    if not can_edit:  # read-only: the norms are shown, not offered for editing
        for each in (form, *formset):
            for field in each.fields.values():
                field.disabled = True
    if request.method == "POST" and form.is_valid() and formset.is_valid():
        with transaction.atomic():
            form.save()
            formset.save()
        messages.success(request, _("Recipe saved. It applies to production entered from now on."))
        return redirect("production:recipes")
    stock = material_stock()
    for line in formset:
        line.stock = stock.get(line.instance.material_id, Decimal(0))
    return render(
        request,
        "production/recipe_form.html",
        {
            "product": product,
            "form": form,
            "formset": formset,
            "can_edit": can_edit,
            "can_delete": request.user.has_perm("production.delete_product"),
            "service_lines": product.recipe.filter(material__kind=Material.Kind.SERVICE).select_related("material"),
        },
    )


@require_POST
@permission(view="production.view_recipeline", change="production.delete_product")
def product_delete(request, pk):
    """Delete a product entered by mistake, with its recipe. One already in production, stock or shipments
    is kept (its history depends on it): switch it off instead."""
    product = get_object_or_404(Product, pk=pk)
    name = product.name
    try:
        product.delete()  # its recipe lines and other names go with it
    except ProtectedError:
        text = _("%(name)s is already in production, stock or shipments, so it can't be deleted.")
        messages.error(request, text % {"name": name} + " " + _("Switch it off instead (uncheck Active)."))
        return redirect("production:recipe_edit", pk=pk)
    messages.success(request, _("Product %(name)s deleted.") % {"name": name})
    return redirect("production:recipes")


@permission(view="production.view_recipeline")
def recipe_export(request):
    """Products, materials, recipes and other product names in Excel, in the form the upload reads back."""
    return exports.xlsx_response(exports.dated_filename(_("Recipes")), recipe_excel.recipe_sheets())


def seed_file(kind: str) -> dict | None:
    """The project's file of ``kind`` (production/seed/), as the load pages list it."""
    path = recipe_excel.seed_path(kind)
    if not path.is_file():
        return None
    stat = path.stat()
    modified = datetime.datetime.fromtimestamp(stat.st_mtime, tz=datetime.UTC)
    return {"path": path, "size": stat.st_size, "modified": modified}


def missing_seed_message(request, kind: str):
    messages.error(
        request,
        _("The project has no such file yet. Write it with: manage.py %(command)s --seed")
        % {"command": f"export_{kind}"},
    )


def seed_download(request, kind: str, back: str):
    response = recipe_excel.seed_response(kind)
    if response is None:
        missing_seed_message(request, kind)
        return redirect(back)
    return response


def load_message(request, report, saved_message):
    if report.errors:
        messages.error(request, _("Nothing was saved: correct the rows listed below and upload again."))
    elif report.saved:
        messages.success(request, saved_message)
    else:
        messages.info(request, _("Checked: nothing was saved. Untick “Only check” to load."))


@permission(view="production.view_recipeline")
def recipe_seed(request):
    """The project's recipes file (production/seed/), e.g. to load into a new server."""
    return seed_download(request, "recipes", "production:recipes")


# Loading recipes may create products and materials, as on a new server.
RECIPE_IMPORT_PERMISSIONS = (
    *RECIPE_EDIT_PERMISSIONS,
    "production.add_product",
    "production.add_productalias",
    "production.change_productalias",
    "production.add_material",
    "production.change_material",
)


@permission(view="production.view_recipeline", change=RECIPE_IMPORT_PERMISSIONS)
def recipe_import(request):
    """Load products, materials, recipes and other product names from Excel, e.g. into a new server's database."""
    seed = seed_file("recipes")
    using_seed = request.method == "POST" and "use_seed" in request.POST and seed
    form = RecipeUploadForm(None if using_seed else request.POST or None, request.FILES or None)
    report = None
    try:
        if using_seed:
            report = recipe_excel.load_recipes(seed["path"], dry_run="dry_run" in request.POST)
        elif request.method == "POST" and form.is_valid():
            report = recipe_excel.load_recipes(form.cleaned_data["file"], dry_run=form.cleaned_data["dry_run"])
    except HandbookError as error:
        if using_seed:
            messages.error(request, str(error))
        else:
            form.add_error("file", str(error))
    if report is not None:
        load_message(request, report, _("Recipes loaded. They apply to production entered from now on."))
    return render(
        request,
        "production/recipe_import.html",
        {
            "form": form,
            "report": report,
            "seed_file": seed,
            "seed_dry_run": not using_seed or "dry_run" in request.POST,
            "can_load": request.user.has_perms(RECIPE_IMPORT_PERMISSIONS),
        },
    )


@permission(view="production.view_material")
def material_export(request):
    """Raw materials and packaging with their current stock in Excel, in the form the upload reads back."""
    filename = exports.dated_filename(_("Materials and packaging"))
    return exports.xlsx_response(filename, recipe_excel.material_sheets())


@permission(view="production.view_material")
def material_seed(request):
    """The project's materials file (production/seed/), e.g. to load into a new server."""
    return seed_download(request, "materials", "production:materials")


MATERIAL_IMPORT_PERMISSIONS = ("production.add_material", "production.change_material")
OPENING_PERMISSIONS = ("production.add_materialmove", "production.change_materialmove")


@permission(view="production.view_material", change=MATERIAL_IMPORT_PERMISSIONS)
def material_import(request):
    """Load raw materials and packaging from Excel, and their stock as opening balances if asked.

    The project's file or an uploaded one. The stock is loaded only for materials
    with no stock movements yet, so a server already in use is never double-counted.
    """
    seed = seed_file("materials")
    using_seed = request.method == "POST" and "use_seed" in request.POST
    form = MaterialUploadForm(request.POST or None, request.FILES or None, use_seed=using_seed)
    can_open = request.user.has_perms(OPENING_PERMISSIONS)
    if not can_open:  # stock is recorded only by those who record stock movements
        del form.fields["opening"], form.fields["opening_date"]
    report = None
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        if using_seed and not seed:
            missing_seed_message(request, "materials")
        else:
            try:
                report = recipe_excel.load_recipes(
                    seed["path"] if using_seed else data["file"],
                    dry_run=data["dry_run"],
                    only=(recipe_excel.MATERIALS,),
                    opening_date=data["opening_date"] if data.get("opening") else None,
                    user=request.user,
                )
            except HandbookError as error:
                form.add_error(None if using_seed else "file", str(error))
    if report is not None:
        load_message(request, report, _("Materials loaded."))
    return render(
        request,
        "production/material_import.html",
        {
            "form": form,
            "report": report,
            "seed_file": seed,
            "can_load": request.user.has_perms(MATERIAL_IMPORT_PERMISSIONS),
            "can_open": can_open,
        },
    )


class MaterialCreateView(PermissionMixin, SuccessMessageMixin, CreateView):
    permission_required = "production.add_material"
    model = Material
    form_class = MaterialForm
    template_name = "production/simple_form.html"
    success_url = reverse_lazy("production:materials")
    success_message = _("Saved.")
    extra_context = {"title": _("New material"), "cancel_url": success_url}


class MaterialUpdateView(PermissionMixin, SuccessMessageMixin, UpdateView):
    permission_required = "production.change_material"
    model = Material
    form_class = MaterialForm
    template_name = "production/simple_form.html"
    success_url = reverse_lazy("production:materials")
    success_message = _("Saved.")
    extra_context = {"title": _("Edit material"), "cancel_url": success_url}

    def get(self, request, *args, **kwargs):
        material = self.get_object()
        if material.kind == Material.Kind.SERVICE:  # kept in the services handbook, with its products
            return redirect("production:service_edit", pk=material.pk)
        return super().get(request, *args, **kwargs)

    def get_success_url(self):
        """Back where it was opened from (e.g. the stock report's list of materials without a price)."""
        from finance_saber.cashbook.views import safe_next

        return safe_next(self.request, self.request.GET.get("next"), str(self.success_url))


class ProductCreateView(PermissionMixin, SuccessMessageMixin, CreateView):
    permission_required = "production.add_product"
    model = Product
    form_class = ProductForm
    template_name = "production/simple_form.html"
    success_message = _("Product added. Now enter its recipe.")
    extra_context = {"title": _("New product"), "cancel_url": reverse_lazy("production:recipes")}

    def get_success_url(self):
        return reverse("production:recipe_edit", args=[self.object.pk])


def moves(request):
    """All stock movements of materials or products, filtered: each with why it happened (the product a material
    went into, the supplier, the customer…), the totals in and out, one item's balance after each movement, and
    the whole filtered list as an Excel download (movements.py)."""
    from . import movements

    target = request.GET.get("target", "materials")
    products = target == "products"
    model, field = (ProductMove, "product") if products else (MaterialMove, "material")
    if not request.user.has_perm(f"production.view_{model._meta.model_name}"):
        raise PermissionDenied
    items = model.objects.select_related(field, "created_by", "run__product").order_by("-date", "-id")
    item_id = request.GET.get("item") if (request.GET.get("item") or "").isdigit() else None
    if item_id:
        items = items.filter(**{f"{field}_id": item_id})
    if request.GET.get("kind"):
        items = items.filter(kind=request.GET["kind"])
    date_from, date_to = parse_date(request.GET.get("from") or ""), parse_date(request.GET.get("to") or "")
    if date_from:
        items = items.filter(date__gte=date_from)
    if date_to:
        items = items.filter(date__lte=date_to)
    if request.GET.get("export") == "xlsx":
        name = _("Finished goods movements") if products else _("Material movements")
        sheets = [movements.sheet(items, products, field)]
        if not products:  # and what each product used of each material, by the batches' recipes
            sheets.append(movements.by_product_sheet(item_id, date_from, date_to))
        return exports.xlsx_response(exports.dated_filename(name), sheets)
    totals = items.filter(is_cancelled=False).aggregate(
        money_in=Sum("quantity", filter=Q(quantity__gt=0)), money_out=Sum("quantity", filter=Q(quantity__lt=0))
    )
    page = Paginator(items, PAGE_SIZE).get_page(request.GET.get("page"))
    why = movements.reasons(page.object_list, products)
    after = movements.balances(model, field, item_id, page.object_list, date_from) if item_id else {}
    for move in page.object_list:
        move.why, move.balance_after = why.get(move.pk), after.get(move.pk)
    query = request.GET.copy()
    query.pop("page", None)
    query["export"] = "xlsx"
    return render(
        request,
        "production/moves.html",
        {
            "page_obj": page,
            "target": target,
            "field": field,
            "kinds": model.Kind.choices,
            "choices": (Product if products else Material).objects.all(),
            "can_cancel": request.user.has_perm(f"production.change_{model._meta.model_name}"),
            "chosen": (Product if products else Material).objects.filter(pk=item_id).first() if item_id else None,
            "total_in": totals["money_in"] or 0,
            "total_out": -(totals["money_out"] or 0),
            "export_url": f"?{query.urlencode()}",
        },
    )


@require_POST
def cancel_move(request, target, pk):
    """Cancel (or restore) a movement entered by hand. Production movements change with their day."""
    model = ProductMove if target == "products" else MaterialMove
    if not request.user.has_perm(f"production.change_{model._meta.model_name}"):
        raise PermissionDenied
    move = get_object_or_404(model, pk=pk, run__isnull=True)
    if move.made_by_document:
        raise Http404
    move.is_cancelled = not move.is_cancelled
    move.save(update_fields=["is_cancelled"])
    messages.success(request, _("Movement cancelled.") if move.is_cancelled else _("Movement restored."))
    return redirect(f"{reverse('production:moves')}?target={target}")


@permission(view="production.import_excel")
def import_excel(request):
    """Load products, materials, stock and recipes from uploaded workbooks.

    The files are read in memory and not kept, so this works on a server that has
    no access to the workbooks' folder. "Only check" shows what would be imported
    without saving; importing again only adds what is still missing.
    """
    form = ImportForm(request.POST or None, request.FILES or None)
    report = None
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            books = importer.read_workbooks(data["recipes"], data["warehouse"])
            report = importer.import_workbooks(
                books,
                data["stock_date"],
                source=f"{data['recipes'].name}/Сбор",
                user=request.user,
                dry_run=data["dry_run"],
            )
        except importer.SheetError as error:
            form.add_error(None, str(error))
        else:
            if report.saved:
                messages.success(request, _("Excel data imported."))
            elif report.unmatched:
                messages.error(request, _("Nothing was imported: some recipe materials are not in the stock list."))
            else:
                messages.info(request, _("Checked: nothing was saved. Untick “Only check” to import."))
    return render(request, "production/import.html", {"form": form, "report": report})


def origin_guess() -> dict[int, str]:
    """{material id: "import"} for materials that came in a foreign currency or on an order in one."""
    receipts = MaterialReceiptLine.objects.filter(receipt__is_cancelled=False).exclude(receipt__currency="UZS")
    orders = MaterialOrderLine.objects.exclude(order__currency="UZS")
    imported = set(receipts.values_list("material_id", flat=True)) | set(orders.values_list("material_id", flat=True))
    return dict.fromkeys(imported, Material.Origin.IMPORT)


@permission(view="production.view_material", change="production.change_material")
def material_origin(request):
    """Imported or local, for every material at once (it is also on each material's own page)."""
    materials = list(Material.objects.exclude(kind=Material.Kind.SERVICE).order_by("kind", "name"))
    if request.method == "POST":
        changed = 0
        for material in materials:
            value = request.POST.get(f"origin_{material.pk}", "")
            if value in Material.Origin.values or value == "":
                if material.origin != value:
                    material.origin = value
                    material.save(update_fields=["origin"])
                    changed += 1
        messages.success(request, _("Saved: %(count)s materials changed.") % {"count": changed})
        from finance_saber.cashbook.views import safe_next

        return redirect(safe_next(request, request.POST.get("next"), reverse("production:material_origin")))
    guess = origin_guess()
    rows = [{"material": material, "value": material.origin or guess.get(material.pk, Material.Origin.LOCAL),
             "guessed": not material.origin} for material in materials]  # fmt: skip
    return render(
        request,
        "production/material_origin.html",
        {"rows": rows, "choices": Material.Origin.choices, "next": request.GET.get("next", ""),
         "unset": sum(1 for row in rows if row["guessed"])},
    )  # fmt: skip


@permission(view="production.view_servicetariff", change="production.add_servicetariff")
def service_tariffs(request):
    """«Тарифы на услуги»: what each contractor charges per unit for bottling and marking, from a date — the finance
    manager keeps them. A batch on «Выпуск за день» names who bottled it; its services cost that contractor's tariff
    on its day, and the contractor is owed them in Settlements («Дт-Кт»). Also what this month's batches owe each."""
    from finance_saber.reporting.expenses import Rates, month_span

    from .models import ServiceTariff
    from .tariffs import bills

    editing = None
    if request.GET.get("edit", "").isdigit():
        editing = get_object_or_404(ServiceTariff, pk=request.GET["edit"])
    if request.method == "POST" and editing and not request.user.has_perm("production.change_servicetariff"):
        raise PermissionDenied
    initial = {}
    if not editing and request.GET.get("contractor", "").isdigit():
        initial["contractor"] = int(request.GET["contractor"])
    form = forms_module.ServiceTariffForm(request.POST or None, instance=editing, initial=initial)
    if request.method == "POST" and form.is_valid():
        tariff = form.save(commit=False)
        if not tariff.pk:
            tariff.created_by = request.user
        try:
            tariff.save()
        except IntegrityError:
            form.add_error("valid_from", _("This contractor already has a price for the service from this date."))
        else:
            messages.success(request, _("Tariff saved."))
            return redirect("production:service_tariffs")
    today = timezone.localdate()
    current = {}  # (service, contractor): the tariff in force today
    for tariff in ServiceTariff.objects.filter(valid_from__lte=today).order_by("valid_from", "pk"):
        current[(tariff.service_id, tariff.contractor_id)] = tariff.pk
    groups = {}
    for tariff in ServiceTariff.objects.select_related("service", "contractor").order_by(
        "contractor__name", "service__name", "-valid_from"
    ):
        tariff.in_force = current.get((tariff.service_id, tariff.contractor_id)) == tariff.pk
        tariff.ahead = tariff.valid_from > today
        groups.setdefault(tariff.contractor, []).append(tariff)
    month = today.replace(day=1)
    owed = bills(*month_span(month), Rates())
    contractors = [(company, rows, owed.get(company.pk)) for company, rows in groups.items()]
    return render(request, "production/service_tariffs.html", {
        "form": form, "editing": editing, "contractors": contractors, "month": month,
        "can_edit": request.user.has_perm("production.add_servicetariff"),
    })  # fmt: skip


@require_POST
@permission(view="production.view_servicetariff", change="production.delete_servicetariff")
def service_tariff_delete(request, pk):
    from .models import ServiceTariff

    get_object_or_404(ServiceTariff, pk=pk).delete()
    messages.success(request, _("Deleted."))
    return redirect("production:service_tariffs")


SERVICE_EDIT_PERMISSIONS = ("production.add_material", "production.change_material", "production.add_recipeline",
                            "production.change_recipeline", "production.delete_recipeline")  # fmt: skip


@permission(view="production.view_material")
def service_list(request):
    """«Услуги»: the work bought per can — bottling, marking — apart from raw materials: each with the products it is
    done for and the contractors that have a price for it."""
    from .models import RecipeLine, ServiceTariff

    items = list(Material.objects.services().order_by("-is_active", "name"))
    products = {}
    for line in RecipeLine.objects.filter(material__in=items).select_related("product").order_by("product__name"):
        products.setdefault(line.material_id, []).append(line)
    tariffs = {}
    for tariff in ServiceTariff.objects.filter(service__in=items).select_related("contractor"):
        tariffs.setdefault(tariff.service_id, set()).add(tariff.contractor.name)
    rows = [(item, products.get(item.pk, []), sorted(tariffs.get(item.pk, ()))) for item in items]
    return render(request, "production/services.html", {
        "rows": rows, "can_edit": request.user.has_perms(SERVICE_EDIT_PERMISSIONS),
    })  # fmt: skip


@permission(view="production.view_material", change=SERVICE_EDIT_PERMISSIONS)
def service_form(request, pk=None):
    """A service and the products it is done for (their recipes get it)."""
    service = get_object_or_404(Material.objects.services(), pk=pk) if pk else None
    form = forms_module.ServiceForm(request.POST or None, instance=service)
    can_edit = request.user.has_perms(SERVICE_EDIT_PERMISSIONS)
    if not can_edit:
        for field in form.fields.values():
            field.disabled = True
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.save()
        messages.success(request, _("Service saved. Its products take it from the next production."))
        return redirect("production:services")
    return render(request, "production/service_form.html", {"form": form, "service": service, "can_edit": can_edit})


@permission(view="production.view_transferprice", change="production.add_transferprice")
def transfer_prices(request):
    """«Трансфертные цены»: what a group distributor (OU7) is billed per unit of each product, from a date. Its
    sales then count at these prices in «Продажа», margin and «Дт-Кт», not at SmartUp's amounts (revenue.py)."""
    from .models import TransferPrice

    editing = None
    if request.GET.get("edit", "").isdigit():
        editing = get_object_or_404(TransferPrice, pk=request.GET["edit"])
    if request.method == "POST" and editing and not request.user.has_perm("production.change_transferprice"):
        raise PermissionDenied
    initial = {}
    if not editing and request.GET.get("company", "").isdigit():
        initial["company"] = int(request.GET["company"])
    form = forms_module.TransferPriceForm(request.POST or None, instance=editing, initial=initial)
    if request.method == "POST" and form.is_valid():
        price = form.save(commit=False)
        if not price.pk:
            price.created_by = request.user
        try:
            price.save()
        except IntegrityError:
            form.add_error("valid_from", _("This organisation already has a price for the product from this date."))
        else:
            messages.success(request, _("Price saved."))
            return redirect("production:transfer_prices")
    today = timezone.localdate()
    current = {}
    for price in TransferPrice.objects.filter(valid_from__lte=today).order_by("valid_from", "pk"):
        current[(price.company_id, price.product_id)] = price.pk
    groups = {}
    for price in TransferPrice.objects.select_related("company", "product").order_by(
        "company__name", "product__name", "-valid_from"
    ):
        price.in_force = current.get((price.company_id, price.product_id)) == price.pk
        price.ahead = price.valid_from > today
        groups.setdefault(price.company, []).append(price)
    return render(request, "production/transfer_prices.html", {
        "form": form, "editing": editing, "groups": list(groups.items()),
        "can_edit": request.user.has_perm("production.add_transferprice"),
    })  # fmt: skip


@require_POST
@permission(view="production.view_transferprice", change="production.delete_transferprice")
def transfer_price_delete(request, pk):
    from .models import TransferPrice

    get_object_or_404(TransferPrice, pk=pk).delete()
    messages.success(request, _("Deleted."))
    return redirect("production:transfer_prices")


@permission(view="production.view_productmove", change=("production.add_productmove", "production.change_productmove"))
def purchases(request):
    """«Покупные товары»: goods bought for resale (Saber Water) coming in — from whom, how many, for how much. Each
    brings its goods into stock at its price without VAT (their cost when sold) and is owed to its supplier in
    «Дт-Кт». A mistake is cancelled (kept, struck through), not deleted."""
    from .models import ProductPurchase

    editing = None
    if request.GET.get("edit", "").isdigit():
        editing = get_object_or_404(ProductPurchase, pk=request.GET["edit"], is_cancelled=False)
    form = forms_module.ProductPurchaseForm(request.POST or None, instance=editing)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            purchase = form.save(commit=False)
            if not purchase.pk:
                purchase.created_by = request.user
            purchase.save()
            purchase.rebuild_moves()
        messages.success(request, _("Purchase saved: the goods are in stock."))
        return redirect("production:purchases")
    items = ProductPurchase.objects.select_related("supplier", "product").order_by("-date", "-pk")
    bought = Product.objects.filter(is_bought=True).order_by("name")
    stock = product_stock()
    return render(request, "production/purchases.html", {
        "form": form, "editing": editing, "items": items[:200],
        "bought": [(product, stock.get(product.pk, Decimal(0))) for product in bought],
        "can_edit": request.user.has_perms(("production.add_productmove", "production.change_productmove")),
    })  # fmt: skip


@require_POST
@permission(change="production.change_productmove")
def purchase_cancel(request, pk):
    from .models import ProductPurchase

    purchase = get_object_or_404(ProductPurchase, pk=pk)
    with transaction.atomic():
        purchase.is_cancelled = not purchase.is_cancelled
        purchase.save(update_fields=["is_cancelled"])
        purchase.rebuild_moves()
    messages.success(request, _("Purchase cancelled.") if purchase.is_cancelled else _("Purchase restored."))
    return redirect("production:purchases")
