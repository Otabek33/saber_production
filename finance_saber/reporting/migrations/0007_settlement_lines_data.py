"""The «Дт-Кт прочие» codes of «Фин оборот» as report lines (108 таможня, 110 ойлик, 111 налоги с ЗП…),
so bank lines can be filed under them as the workbook does. A code already taken is left as it is."""

from django.db import migrations

LINES = [
    ("assets", "", "Основные средства", 119),
    ("settlements", "", "Таможенные платежи по перечислению", 108),
    ("settlements", "Зарплата", "Выплата зарплаты (ойлик)", 110),
    ("settlements", "Зарплата", "Налоги с зарплаты (уплата)", 111),
    ("settlements", "", "Сертификаты (оплата)", 112),
    ("settlements", "", "Финансовый заём", 113),
    ("settlements", "", "Биржа / офшор", 114),
    ("settlements", "", "Долги сотрудников", 115),
    ("settlements", "", "Другие местные", 122),
]


def forward(apps, schema_editor):
    ReportLine = apps.get_model("reporting", "ReportLine")
    position = (ReportLine.objects.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    for offset, (section, group, name, code) in enumerate(LINES):
        if ReportLine.objects.filter(code=code).exists() or ReportLine.objects.filter(section=section, name=name).exists():
            continue
        ReportLine.objects.create(section=section, group=group, name=name, code=code, position=position + offset)


class Migration(migrations.Migration):
    dependencies = [("reporting", "0006_settlement_lines")]

    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
