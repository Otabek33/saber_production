"""The report lines to start from: the old workbook's «Расходы» lines with their «оборот» codes."""

from django.db import migrations


def seed(apps, schema_editor):
    from finance_saber.reporting.lines import LINES

    ReportLine = apps.get_model("reporting", "ReportLine")
    for position, (section, group, name, code) in enumerate(LINES, start=1):
        ReportLine.objects.get_or_create(
            section=str(section), name=name, defaults={"group": group, "code": code, "position": position * 10}
        )


class Migration(migrations.Migration):
    dependencies = [("reporting", "0001_initial")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
