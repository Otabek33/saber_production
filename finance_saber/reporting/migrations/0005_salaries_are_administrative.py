"""Every salary is administrative: none is counted in the cost of goods.

What was filed under «Зарплата производство» / «Налоги с зарплаты производство» (cash-book categories,
supplier bills, accruals) moves to the administrative «Зарплата» / «Налог с зарплаты», which take the
«Фин оборот» codes 1 and 2; the two production lines are switched off (kept, as history may name them).
"""

from django.db import migrations

MOVES = {"Зарплата производство": "Зарплата", "Налоги с зарплаты производство": "Налог с зарплаты"}


def forward(apps, schema_editor):
    ReportLine = apps.get_model("reporting", "ReportLine")
    Accrual = apps.get_model("reporting", "Accrual")
    Category = apps.get_model("cashbook", "Category")
    Bill = apps.get_model("purchases", "Bill")
    for old_name, new_name in MOVES.items():
        old = ReportLine.objects.filter(section="production", name=old_name).first()
        new = ReportLine.objects.filter(section="admin", name=new_name).first()
        if old is None or new is None:
            continue
        Category.objects.filter(report_line=old).update(report_line=new)
        Bill.objects.filter(report_line=old).update(report_line=new)
        for accrual in Accrual.objects.filter(line=old):
            target = Accrual.objects.filter(month=accrual.month, line=new).first()
            if target is None:
                accrual.line = new
                accrual.save(update_fields=["line"])
            elif target.currency == accrual.currency:
                target.amount += accrual.amount
                target.save(update_fields=["amount"])
                accrual.delete()
        code, old.code, old.is_active, old.accrual = old.code, None, False, False
        old.save(update_fields=["code", "is_active", "accrual"])
        if new.code is None and code is not None:
            new.code = code
            new.save(update_fields=["code"])


class Migration(migrations.Migration):
    dependencies = [
        ("reporting", "0004_accrual_lines"),
        ("cashbook", "0019_bank_reservations_as_transfers"),
        ("purchases", "0002_bill_report_line"),
    ]

    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
