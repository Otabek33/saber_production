"""«Инкасса & Розница» belongs to another organisation: out of «Фин оборот» and the expenses report."""

from django.db import migrations


def forward(apps, schema_editor):
    apps.get_model("cashbook", "CashDesk").objects.filter(slug="inkassa").update(in_fin_turnover=False)


def backward(apps, schema_editor):
    apps.get_model("cashbook", "CashDesk").objects.filter(slug="inkassa").update(in_fin_turnover=True)


class Migration(migrations.Migration):
    dependencies = [("cashbook", "0020_desk_in_fin_turnover")]

    operations = [migrations.RunPython(forward, backward)]
