"""Stock movements explained (production:moves): each with the reason behind it and, for one item, the balance after it.

* **Why**: consumption — the product it went into, the batch's size, linked to the batch; receipt — the supplier
  and the document, linked to the receipt; a finished good's output — its batch; shipment or return — the
  customer and the waybill; purchase — the bought goods' document; opening — where it came from (the «БАЛАНС»
  workbook, a warehouse file); count and write-off — the note typed with them.
* **Balance**: with one item chosen, the stock after each movement (cancelled ones don't move it), from what was
  there before the period.
* **Excel**: every movement the filters show, not one page, with the same reason.
"""

import datetime
from dataclasses import dataclass
from decimal import Decimal

from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy as _lazy

ZERO = Decimal(0)


@dataclass
class Reason:
    text: str
    url: str = ""


def _document_pk(source: str, prefix: str) -> int | None:
    """The document's pk in a movement's source («receipt:12:34», «shipment:5:6», «purchase:7»)."""
    if not source.startswith(prefix):
        return None
    part = source[len(prefix) :].split(":")[0]
    return int(part) if part.isdigit() else None


def reasons(moves, products: bool) -> dict:
    """{move pk: Reason} for the movements given, their documents read in a few queries."""
    from .models import MaterialReceipt, ProductPurchase, ProductShipment

    moves = list(moves)
    receipts = {pk for move in moves if (pk := _document_pk(move.source, "receipt:"))}
    shipments = {pk for move in moves if (pk := _document_pk(move.source, "shipment:"))}
    purchases = {pk for move in moves if (pk := _document_pk(move.source, "purchase:"))}
    receipts = MaterialReceipt.objects.select_related("supplier").in_bulk(receipts) if receipts else {}
    shipments = ProductShipment.objects.select_related("customer").in_bulk(shipments) if shipments else {}
    purchases = ProductPurchase.objects.select_related("supplier").in_bulk(purchases) if purchases else {}
    by_norms = {} if products else _by_norms([move for move in moves if move.source.startswith(USE)])
    found = {}
    for move in moves:
        if not products and move.source.startswith(USE):
            found[move.pk] = _used_by_norms(move, by_norms)
        else:
            found[move.pk] = _reason(move, products, receipts, shipments, purchases)
    return found


# A month loaded from the «БАЛАНС» workbook («Зона сборки»): its batches don't move stock, the month's figures do.
USE = "balance:use:"
WORKBOOK = {
    "balance:other-in:": _lazy("Other receipt («Зона сборки»)"),
    "balance:other-out:": _lazy("Other issue («Зона сборки»)"),
    "balance:reconcile:": _lazy("Reconciled with the stock count"),
    "balance:ship:": _lazy("Shipped («Зона сборки»)"),
    "balance:make:": _lazy("Produced («Зона сборки»)"),
}


def _by_norms(moves) -> dict:
    """{(month, material id): [(product, quantity)]}: what the month's batches used of each material by their recipes —
    how a workbook month's «used by the norms» splits by product."""
    from django.db.models import Sum
    from django.db.models.functions import TruncMonth

    from .models import RunLine

    if not moves:
        return {}
    months = {move.date.replace(day=1) for move in moves}
    materials = {move.material_id for move in moves}
    found = {}
    lines = (RunLine.objects.filter(material_id__in=materials, run__status="posted",
                                    run__date__gte=min(months), run__date__lt=_next(max(months)))
             .annotate(month=TruncMonth("run__date")).values("month", "material_id", "run__product__name")
             .annotate(used=Sum("consumed")).order_by("-used"))  # fmt: skip
    for line in lines:
        if line["used"]:
            key = (line["month"], line["material_id"])
            found.setdefault(key, []).append((line["run__product__name"], line["used"]))
    return found


def _next(month):
    return (month.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)


def _used_by_norms(move, by_norms) -> Reason:
    split = by_norms.get((move.date.replace(day=1), move.material_id), [])
    url = reverse("production:batches") + f"?month={move.date:%Y-%m}"
    if not split:
        return Reason(_("Used in production by the norms («Зона сборки»)"), url)
    parts = "; ".join(f"{name} — {_number(used)}" for name, used in split)
    return Reason(_("Used by the norms for: %(products)s") % {"products": parts}, url)


def _number(value) -> str:
    return f"{value:,.3f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",")


def _reason(move, products, receipts, shipments, purchases) -> Reason:
    run = move.run if move.run_id else None
    if run is not None:
        batch = reverse("production:batch", args=[run.pk])
        if products:
            return Reason(
                _("Batch of %(date)s, %(quantity)s pcs")
                % {"date": run.date.strftime("%d.%m.%Y"), "quantity": f"{run.quantity:,}".replace(",", " ")},
                batch,
            )
        return Reason(_("For %(product)s: batch of %(date)s, %(quantity)s pcs") % {
            "product": run.product.name, "date": run.date.strftime("%d.%m.%Y"),
            "quantity": f"{run.quantity:,}".replace(",", " ")}, batch)  # fmt: skip
    if (pk := _document_pk(move.source, "receipt:")) and pk in receipts:
        receipt = receipts[pk]
        return Reason(_("Receipt from %(supplier)s, № %(number)s") % {
            "supplier": receipt.supplier.name, "number": receipt.number or "—"},
            reverse("production:receipt", args=[pk]))  # fmt: skip
    if (pk := _document_pk(move.source, "shipment:")) and pk in shipments:
        shipment = shipments[pk]
        text = _("Return from %(customer)s") if shipment.is_return else _("Shipped to %(customer)s")
        return Reason(text % {"customer": shipment.customer.name}, reverse("production:shipment_detail", args=[pk]))
    if (pk := _document_pk(move.source, "purchase:")) and pk in purchases:
        purchase = purchases[pk]
        return Reason(_("Bought from %(supplier)s") % {"supplier": purchase.supplier.name},
                      reverse("production:purchases"))  # fmt: skip
    for prefix, name in WORKBOOK.items():
        if move.source.startswith(prefix):
            return Reason(str(name))
    if move.kind == "opening":
        if "БАЛАНС" in move.note or move.source.startswith("balance:"):
            return Reason(_("Opening balance from the «БАЛАНС» workbook"))
        if "/Сбор" in move.source:
            return Reason(_("Opening balance from the warehouse file"))
        return Reason(_("Opening balance") + (f": {move.note}" if move.note else ""))
    if not move.source and move.kind in ("receipt", "write_off", "adjustment"):
        return Reason(_("Entered by hand") + (f": {move.note}" if move.note else ""))
    return Reason(move.note or "")


def balances(model, field: str, item_id, moves, date_from: datetime.date | None) -> dict:
    """{move pk: stock after it} of one item, for the movements given — counted from everything before them."""
    moves = sorted(moves, key=lambda move: (move.date, move.pk))
    if not moves:
        return {}
    first = moves[0]
    before = model.objects.filter(**{f"{field}_id": item_id}, is_cancelled=False).filter(
        _before(first.date, first.pk)).values_list("quantity", flat=True)  # fmt: skip
    running = sum(before, ZERO)
    found = {}
    for move in moves:
        if not move.is_cancelled:
            running += move.quantity
        found[move.pk] = running
    return found


def _before(date, pk):
    from django.db.models import Q

    return Q(date__lt=date) | Q(date=date, pk__lt=pk)


def sheet(moves, products: bool, field: str):
    """The movements as an Excel sheet: date, item, type, in, out, why, note, author, cancelled."""
    from finance_saber.cashbook import exports

    moves = list(moves)
    why = reasons(moves, products)
    headers = [_("Date"), _("Product") if products else _("Material"), _("Unit"), _("Type"), _("In"), _("Out"),
               _("Why"), _("Note"), _("Author"), _("Status")]  # fmt: skip
    rows = []
    for move in moves:
        item = getattr(move, field)
        rows.append([
            move.date, item.name, "" if products else item.unit, move.get_kind_display(),
            move.quantity if move.quantity > 0 else None, -move.quantity if move.quantity < 0 else None,
            why[move.pk].text, "" if move.source or move.run_id or move.note in why[move.pk].text else move.note,
            str(move.created_by or ""), _("cancelled") if move.is_cancelled else "",
        ])  # fmt: skip
    title = _("Finished goods movements") if products else _("Material movements")
    return exports.Sheet(title, headers, rows, money_columns=(4, 5))


def by_product_sheet(material_id, date_from, date_to):
    """What each product used of each material in the period (the batches' recipes, month by month)."""
    from django.db.models import Sum
    from django.db.models.functions import TruncMonth

    from finance_saber.cashbook import exports

    from .models import RunLine

    lines = RunLine.objects.filter(run__status="posted", consumed__gt=0)
    if material_id:
        lines = lines.filter(material_id=material_id)
    if date_from:
        lines = lines.filter(run__date__gte=date_from)
    if date_to:
        lines = lines.filter(run__date__lte=date_to)
    rows = [
        [line["month"], line["material__name"], line["material__unit"], line["run__product__name"], line["used"]]
        for line in lines.annotate(month=TruncMonth("run__date"))
        .values("month", "material__name", "material__unit", "run__product__name")
        .annotate(used=Sum("consumed")).order_by("month", "material__name", "-used")
    ]  # fmt: skip
    headers = [_("Month"), _("Material"), _("Unit"), _("Product"), _("Used")]
    return exports.Sheet(_("Used by product"), headers, rows, money_columns=(4,))
