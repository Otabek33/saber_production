"""Payments to import suppliers (Турция, 105.3…) go on the line of the company codes (73), so the expenses report
shows each company's paid and returned money on one row, as «Оборот» does, instead of under «Не привязано»."""

from django.db import migrations


def forward(apps, schema_editor):
    ReportLine = apps.get_model("reporting", "ReportLine")
    Category = apps.get_model("cashbook", "Category")
    line = ReportLine.objects.filter(section="partners", code=73).first()
    if line is not None:
        Category.objects.filter(name__iexact="Импорт поставщики", report_line__isnull=True).update(report_line=line)


class Migration(migrations.Migration):
    dependencies = [("reporting", "0007_settlement_lines_data"), ("cashbook", "0023_counterparty_category")]

    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
