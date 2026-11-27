"""Bottling and marking: the services the old workbook's «Зона сборки» costs per can.

Each becomes a material of the type «Услуга», in the recipes at 1 per can as in the workbook: bottling
by the product's size (450, 330, 250 ml cans; 1 l and 0.5 l PET), marking on every product. Their
price each month is that month's acts (receipts of the service), so it follows what was charged.
A recipe line already there is left as it is; «Услуга Розлив pepsi» is in no recipe (no such product).
An empty database is left alone: its materials come from the project files (see material_seed).
"""

from decimal import Decimal

from django.db import migrations

SERVICES = {
    "Услуга Розлив 450": Decimal("0.450"),
    "Услуга Розлив 330": Decimal("0.330"),
    "Услуга Розлив 250": Decimal("0.250"),
    "Услуга Розлив 1 л пет": Decimal("1.000"),
    "Услуга Розлив 0,5 л пет": Decimal("0.500"),
    "Услуга Розлив pepsi": None,
    "Маркировка": "all",
}


def forward(apps, schema_editor):
    Material = apps.get_model("production", "Material")
    Product = apps.get_model("production", "Product")
    RecipeLine = apps.get_model("production", "RecipeLine")
    if not Material.objects.exists():
        return
    for name, volume in SERVICES.items():
        material, _ = Material.objects.get_or_create(name=name, defaults={"unit": "шт", "kind": "service"})
        if volume is None:
            continue
        products = Product.objects.all() if volume == "all" else Product.objects.filter(volume=volume)
        for product in products:
            if product.recipe.exists():  # only products that have a recipe at all
                position = (product.recipe.order_by("-position").values_list("position", flat=True).first() or 0) + 1
                RecipeLine.objects.get_or_create(
                    product=product, material=material, defaults={"quantity_per_unit": 1, "position": position}
                )


def backward(apps, schema_editor):
    Material = apps.get_model("production", "Material")
    RecipeLine = apps.get_model("production", "RecipeLine")
    RecipeLine.objects.filter(material__name__in=SERVICES, material__kind="service").delete()


class Migration(migrations.Migration):
    dependencies = [("production", "0030_material_kind_service")]

    operations = [migrations.RunPython(forward, backward)]
