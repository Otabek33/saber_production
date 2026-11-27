"""Salaries, taxes, depreciation and exchange differences: counted as charged, like the old workbook."""

from django.db import migrations


def mark(apps, schema_editor):
    from finance_saber.reporting.lines import ACCRUAL_LINES

    apps.get_model("reporting", "ReportLine").objects.filter(name__in=ACCRUAL_LINES).update(accrual=True)


class Migration(migrations.Migration):
    dependencies = [("reporting", "0003_accruals")]
    operations = [migrations.RunPython(mark, migrations.RunPython.noop)]
