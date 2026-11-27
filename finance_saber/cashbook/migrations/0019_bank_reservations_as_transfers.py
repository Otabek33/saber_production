"""The bank's other accounts, and the reservations for a conversion moved onto them.

«Банк» keeps, besides the main UZS account, the conversion block, the USD and RUB currency
accounts and the export account (as in «Фин оборот»). A reservation («Резервирование сум ср-в для
конв…») was recorded as paying import suppliers; it only moves money to the conversion block, so it
becomes a transfer there. The supplier is paid later, from the currency account.
"""

from django.db import migrations
from django.db.models import F

BANK_SLUG = "bank"
SUB_ACCOUNTS = ["bank_block", "bank_usd", "bank_exp", "bank_rub"]
ARTICLE = "Конвертация"
# category name -> report line code («Статьи отчётности»)
CATEGORIES = {
    "Резервирование на конвертацию": 70,
    "Конвертация валюты": 70,
    "Продажа валюты": 71,
}
RESERVE = "Резервирование на конвертацию"


def forward(apps, schema_editor):
    CashDesk = apps.get_model("cashbook", "CashDesk")
    Article = apps.get_model("cashbook", "Article")
    Category = apps.get_model("cashbook", "Category")
    Operation = apps.get_model("cashbook", "Operation")
    ReportLine = apps.get_model("reporting", "ReportLine")
    desk = CashDesk.objects.filter(slug=BANK_SLUG).first()
    if desk is None:
        return
    desk.accounts = list(dict.fromkeys([*desk.accounts, *SUB_ACCOUNTS]))
    desk.save(update_fields=["accounts"])
    article, _ = Article.objects.get_or_create(name=ARTICLE, defaults={"kind": "transfer", "position": 900})
    article.desks.add(desk)
    lines = {line.code: line for line in ReportLine.objects.filter(code__in=set(CATEGORIES.values()))}
    for name, code in CATEGORIES.items():
        Category.objects.get_or_create(article=article, name=name, defaults={"report_line": lines.get(code)})
    reserve = Category.objects.get(article=article, name=RESERVE)
    Operation.objects.filter(
        desk=desk, kind="expense", account="bank", note__icontains="Резервирование", is_cancelled=False
    ).filter(note__icontains="конв").update(
        kind="transfer", to_account="bank_block", to_amount=F("amount"), category=reserve
    )

def backward(apps, schema_editor):
    Operation = apps.get_model("cashbook", "Operation")
    Category = apps.get_model("cashbook", "Category")
    imports = Category.objects.filter(article__name="Импорт поставщики", name="Импорт поставщики").first()
    if imports is None:
        return
    Operation.objects.filter(
        desk__slug=BANK_SLUG, kind="transfer", account="bank", to_account="bank_block", category__name=RESERVE
    ).update(kind="expense", to_account="", to_amount=None, category=imports)


class Migration(migrations.Migration):
    dependencies = [
        ("cashbook", "0018_bank_sub_accounts"),
        ("reporting", "0004_accrual_lines"),
    ]

    operations = [migrations.RunPython(forward, backward)]
