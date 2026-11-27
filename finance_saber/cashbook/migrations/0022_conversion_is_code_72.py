"""A conversion (block → USD or RUB account) is «Фин оборот» code 72 «Переброска средств», as the workbook
files it; only the reservation (main account → block) is 70 «Конвертация»."""

from django.db import migrations


def forward(apps, schema_editor):
    Category = apps.get_model("cashbook", "Category")
    ReportLine = apps.get_model("reporting", "ReportLine")
    line = ReportLine.objects.filter(code=72).first()
    if line is not None:
        Category.objects.filter(article__name="Конвертация", name="Конвертация валюты").update(report_line=line)


def backward(apps, schema_editor):
    Category = apps.get_model("cashbook", "Category")
    ReportLine = apps.get_model("reporting", "ReportLine")
    line = ReportLine.objects.filter(code=70).first()
    if line is not None:
        Category.objects.filter(article__name="Конвертация", name="Конвертация валюты").update(report_line=line)


class Migration(migrations.Migration):
    dependencies = [("cashbook", "0021_inkassa_is_another_organisation"), ("reporting", "0005_salaries_are_administrative")]

    operations = [migrations.RunPython(forward, backward)]
