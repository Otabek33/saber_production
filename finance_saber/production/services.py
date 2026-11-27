"""Production operations: record a day's output, check materials, count stock."""

import datetime
import math
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from .models import (
    Material,
    MaterialMove,
    Product,
    ProductionRun,
    ProductMove,
    RecipeLine,
    RunLine,
    material_stock,
    product_stock,
    round_quantity,
)


@dataclass
class MaterialNeed:
    material: Material
    needed: Decimal  # for the quantities being entered
    stock_after: Decimal  # stock once they are recorded

    @property
    def is_short(self) -> bool:
        return self.stock_after < 0


def recipe_lines(product: Product, run: ProductionRun | None = None) -> list[RunLine]:
    """The recipe a run of ``product`` uses: the run's own if it has one, else the product's current recipe."""
    if run is not None and run.pk:
        lines = list(run.lines.select_related("material"))
        if lines:
            return lines
    return [
        RunLine(
            material=line.material,
            quantity_per_unit=line.quantity_per_unit,
            allowed_loss=line.allowed_loss,
            position=line.position,
        )
        for line in product.recipe.select_related("material")
    ]


def material_needs(quantities: dict[Product, int], date=None) -> list[MaterialNeed]:
    """Materials the given production uses, and the stock left after it.

    A product already made that day uses that run's own recipe, defect and brewed
    quantity; others use the product's current recipe. Re-saving a day replaces its
    runs, so what that day's runs already consumed is added back before
    subtracting the new needs.
    """
    needs: dict[int, Decimal] = {}
    runs = {}
    if date:
        runs = {run.product_id: run for run in ProductionRun.objects.filter(date=date, product__in=quantities)}
    for product, quantity in quantities.items():
        if not quantity:
            continue
        saved = runs.get(product.pk)
        planned = ProductionRun(
            product=product, quantity=quantity, batch_quantity=saved.batch_quantity if saved else None
        )
        for line in recipe_lines(product, saved):
            needs[line.material_id] = needs.get(line.material_id, Decimal(0)) + line.consumption(planned)
    if not needs:
        return []
    stock = material_stock()
    already = {}
    if date:
        already = MaterialMove.objects.filter(run__date=date, run__product__in=quantities).stock_by("material_id")
    materials = Material.objects.in_bulk(needs)
    return [
        MaterialNeed(
            material=materials[pk],
            needed=needed,
            stock_after=stock.get(pk, Decimal(0)) - already.get(pk, Decimal(0)) - needed,
        )
        for pk, needed in sorted(needs.items(), key=lambda item: materials[item[0]].name)
    ]


@transaction.atomic
def save_day(date, quantities: dict[Product, int], user=None, post: bool = True, contractors=None) -> int:
    """Record each product's output for ``date``: posted (stock moves) or as a draft (it doesn't).

    0 removes a draft (it never moved stock). A posted run is left as it is: once
    produced, a batch changes only through its correction (views.batch_correct), with
    the right to, a reason and the action log. Returns how many runs changed.
    """
    Status = ProductionRun.Status
    wanted = Status.POSTED if post else Status.DRAFT
    changed = 0
    runs = {run.product_id: run for run in ProductionRun.objects.filter(date=date, product__in=quantities)}
    for product, quantity in quantities.items():
        run = runs.get(product.pk)
        if run is not None and run.is_posted:
            continue  # produced: corrected on its batch page, not here
        if not quantity:
            if run is None or run.is_cancelled:
                continue
            if run.is_draft:
                run.delete()
                changed += 1
                continue
            run.status = Status.CANCELLED
        elif run is None:
            run = ProductionRun(date=date, product=product, quantity=quantity, status=wanted, created_by=user)
        elif (
            run.quantity == quantity
            and run.status == wanted
            and (contractors is None or run.contractor == contractors.get(product))
        ):
            continue
        else:
            run.quantity, run.status = quantity, wanted
        if contractors is not None and run.status != Status.CANCELLED:
            run.contractor = contractors.get(product)  # who bottled it: its tariff prices the services
        run.save()
        run.rebuild_moves()
        changed += 1
    return changed


def delete_draft(run: ProductionRun) -> None:
    """Delete a draft: it never moved stock or counted anywhere. Posted runs are cancelled instead."""
    if not run.is_draft:
        raise ValueError(_("Only a draft can be deleted; cancel posted production instead."))
    run.delete()


class PostedBatch(ValueError):
    """A posted production run can't be re-saved: it is corrected on its batch page."""


@dataclass
class CalculationLine:
    """A line of the production calculation as entered: the norm is per unit (cans)."""

    material: Material
    quantity_per_unit: Decimal
    defect: Decimal = Decimal(0)
    allowed_loss: Decimal = Decimal(2)
    defect_reason: str = ""
    used: Decimal | None = None  # typed by hand: the real use instead of the norm's


@transaction.atomic
def save_calculation(
    date,
    product: Product,
    quantity: int,
    batch_quantity: int | None,
    lines: list[CalculationLine],
    user=None,
    update_recipe: bool = True,
    post: bool = True,
    contractor=False,
) -> tuple[ProductionRun, bool]:
    """Record a product's production for a day with the recipe it was made with.

    The run's own recipe is replaced by ``lines``. If this is the product's latest
    production, its recipe becomes these norms too, so the next production starts
    from them; correcting an older day leaves the current recipe alone. Returns the
    run and whether the product's recipe was updated.
    """
    run = ProductionRun.objects.filter(date=date, product=product).first()
    if run is not None and run.is_posted:
        # Produced: its materials are corrected on its batch page (views.batch_correct), not re-saved.
        raise PostedBatch(_("This production is posted: correct it on its batch page («Исправить расход»)."))
    if run is None:
        run = ProductionRun(date=date, product=product, created_by=user)
    run.quantity = quantity
    if contractor is not False:  # who bottled it (False: as it was)
        run.contractor = contractor
    run.batch_quantity = batch_quantity if batch_quantity and batch_quantity != quantity else None
    run.status = ProductionRun.Status.POSTED if post else ProductionRun.Status.DRAFT
    run.save()
    run.lines.all().delete()
    RunLine.objects.bulk_create(
        RunLine(
            run=run,
            material=line.material,
            quantity_per_unit=line.quantity_per_unit,
            defect=line.defect,
            defect_reason=line.defect_reason if line.defect else "",
            used=line.used,
            allowed_loss=line.allowed_loss,
            position=position,
        )
        for position, line in enumerate(lines, start=1)
    )
    run.rebuild_moves()

    is_latest = not product.runs.not_cancelled().filter(date__gt=date).exists()
    if not (update_recipe and is_latest):
        return run, False
    current = {line.material_id: line for line in product.recipe.all()}
    wanted = {line.material.pk: (position, line) for position, line in enumerate(lines, start=1)}
    product.recipe.exclude(material_id__in=wanted).delete()
    for material_id, (position, line) in wanted.items():
        recipe_line = current.get(material_id) or RecipeLine(product=product, material=line.material)
        recipe_line.quantity_per_unit = line.quantity_per_unit or Decimal("0.0000000001")
        recipe_line.allowed_loss = line.allowed_loss
        recipe_line.position = position
        recipe_line.save()
    return run, True


def units_possible(products) -> dict[int, int]:
    """{product id: how many units current material stock allows}, by each product's recipe."""
    stock = material_stock()
    result = {}
    for product in products:
        limits = [
            math.floor(max(stock.get(line.material_id, Decimal(0)), Decimal(0)) / line.quantity_per_unit)
            for line in product.recipe.all()
        ]
        result[product.pk] = min(limits) if limits else 0
    return result


def count_stock(item, counted: Decimal, date, note="", user=None):
    """Record a stock count: a movement for the difference between the books and ``counted``."""
    if isinstance(item, Material):
        current = material_stock().get(item.pk, Decimal(0))
        model, field = MaterialMove, "material"
    else:
        current = product_stock().get(item.pk, Decimal(0))
        model, field = ProductMove, "product"
    return model.objects.create(
        **{field: item},
        date=date,
        kind=model.Kind.ADJUSTMENT,
        quantity=round_quantity(counted - current),
        counted=counted,
        note=note,
        created_by=user,
    )


# --- Finished goods' opening balance --------------------------------------------------------------------

OPENING_SOURCE = "opening:product:"  # + the product id: one opening per product


def product_openings() -> dict[int, ProductMove]:
    """{product id: its opening-balance movement} (one per product, entered on the opening page)."""
    return {
        move.product_id: move
        for move in ProductMove.objects.filter(
            kind=ProductMove.Kind.OPENING, source__startswith=OPENING_SOURCE, is_cancelled=False
        )
    }


def default_opening_date():
    """The day before finished goods first moved (a shipment or production): the opening comes before them."""
    first = ProductMove.objects.posted().exclude(source__startswith=OPENING_SOURCE)
    first = first.order_by("date").values_list("date", flat=True)
    first = first.first()
    return first - datetime.timedelta(days=1) if first else timezone.localdate()


@transaction.atomic
def set_product_openings(date, quantities: dict, user=None) -> int:
    """Each product's opening balance on ``date``: what was in stock before anything was recorded.

    One movement per product, dated ``date`` (all products on the same day). Saving again
    replaces it; 0 or empty removes it. Returns how many changed.
    """
    existing = product_openings()
    changed = 0
    for product, quantity in quantities.items():
        move = existing.get(product.pk)
        if not quantity:
            if move is not None:
                move.delete()
                changed += 1
            continue
        if move is None:
            ProductMove.objects.create(
                product=product, date=date, kind=ProductMove.Kind.OPENING, quantity=quantity,
                source=f"{OPENING_SOURCE}{product.pk}", note=str(_("Opening balance")), created_by=user,
            )  # fmt: skip
            changed += 1
        elif move.quantity != quantity or move.date != date:
            move.quantity, move.date = quantity, date
            move.save(update_fields=["quantity", "date"])
            changed += 1
    return changed
