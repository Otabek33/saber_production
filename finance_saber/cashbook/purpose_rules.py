"""Payments to the state budget told apart by their purpose, as «Фин оборот» codes them.

The tax office, the treasury and МУНИС are one counterparty each, but what is paid differs: VAT,
excise, profit tax, the taxes on salaries, customs, property, water and land. A bank line whose
counterparty files it under the budget article («Гос Бюджет») goes, by the words of its purpose, to the
report line of that tax; anything else stays where the counterparty files it («Другие налоги»).
Only payments out, and only to the budget: a customer's «в т.ч. НДС» changes nothing.
"""

import re

from .models import Article, ArticleKind, Category, Kind

BUDGET_ARTICLE = "Гос Бюджет"
# (purpose words, «Фин оборот» code of the report line); the first that matches wins.
RULES = [
    (r"инпс|жнпс|ндфл|доход\w* физ|физ\w* лиц|jismoniy shaxs|ijtimoiy|социальн|пенсион|\bесп\b", 111),
    (r"таможен|bojxona|угтк|\bгтк\b|божхона", 108),
    (r"акциз|aksiz", 54),
    (r"\bндс\b|qqs|qo.shilgan qiymat|добавленн", 55),
    (r"прибыл|foyda solig", 53),
    (r"имуществ|mol.mulk", 51),
    (r"вод\w* ресурс|земел|yer solig|suv resurs", 52),
]
COMPILED = [(re.compile(pattern, re.IGNORECASE), code) for pattern, code in RULES]


def code_of(purpose: str) -> int | None:
    for pattern, code in COMPILED:
        if pattern.search(purpose or ""):
            return code
    return None


def refine(category: Category, purpose: str, kind: str) -> Category:
    """A budget payment's category by its purpose; any other category as it is."""
    if kind != Kind.EXPENSE or category.article.name != BUDGET_ARTICLE:
        return category
    code = code_of(purpose)
    if code is None:
        return category
    from finance_saber.reporting.models import ReportLine

    line = ReportLine.objects.filter(code=code).first()
    if line is None:
        return category
    article = (
        category.article
        if category.article.accepts(kind)
        else Article.objects.get_or_create(name=BUDGET_ARTICLE, defaults={"kind": ArticleKind.EXPENSE})[0]
    )
    found, _ = Category.objects.get_or_create(article=article, name=line.name, defaults={"report_line": line})
    if found.report_line_id is None:
        found.report_line = line
        found.save(update_fields=["report_line"])
    return found
