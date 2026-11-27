"""Distributor compensations (компенсация дистрибьюторам): loading the month's «Компенсация» workbook, and the
check against «Дт-Кт».

The workbook's «Лист1» has two parts side by side:

* left, the sales agents: «Регион» (the distributor's SmartUp «Организация»), the work zone, the agent, the pay
  due («Кулга олиш») and the sales («Продажа»);
* right, a row per distributor: «Организация», «Название фирмы», «ПРОДАЖА ОБЪЁМ», «%», «ИТОГ ЗРП», then
  «Компенсация-1 зп» (pay less its % of sales), «-2 omd», «-3 акции», «-4 брак», «ИТОГ», «НДС», «Сумма с НДС».

Each distributor becomes a Compensation of the month with its agents' lines; its pay or sales typed in the
file instead of the agents' sum are kept as typed. Loading a month again replaces it. The firm is found by its
name (or a name chosen for it before, kept as an alias).

In «Дт-Кт» a distributor's «Услуги» are what 1C has: ``check`` puts the calculation beside them, in USD at the
month's last rate.
"""

import datetime
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

import openpyxl
from django.db import transaction
from django.utils.translation import gettext as _

from finance_saber.cashbook.company_codes import normal
from finance_saber.cashbook.handbooks import HandbookError
from finance_saber.cashbook.models import Company, CompanyAlias
from finance_saber.reporting.expenses import Rates, month_span

from .models import Compensation, CompensationAgent, EntryKind

ZERO = Decimal(0)
TOLERANCE = Decimal(1)  # UZS: the file's own sum and the agents' are the same
SHEET = "Лист1"
MONTHS = {  # in a file name: «…_октябрь_2026…»
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6, "июл": 7, "август": 8, "сентябр": 9,
    "октябр": 10, "ноябр": 11, "декабр": 12,
}  # fmt: skip
FIRM = {  # the distributors' headings (lower case) → field
    "организация": "region",
    "название фирмы": "name",
    "продажа объём": "sales",
    "продажа объем": "sales",
    "%": "share",
    "итог зрп": "salaries",
    "компенсация-1 зп": "salary_part",
    "компенсация-2 omd": "omd",
    "компенсация-3 акции": "promotions",
    "компенсация-4 брак": "defects",
    "итог": "total",
    "сумма с ндс": "with_vat",
}
AGENT = {"регион": "region", "и. ф. о.": "name", "кулга олиш": "salary", "продажа": "sales"}


def month_of(filename: str) -> datetime.date | None:
    """The month a file name says, e.g. «Компенсация_…_октябрь_2026_фин_.xlsx»."""
    text = filename.lower()
    year = re.search(r"20\d\d", text)
    if not year:
        return None
    for stem, number in sorted(MONTHS.items(), key=lambda item: -len(item[0])):
        if re.search(rf"(?<![а-я]){stem}[а-я]*", text):
            return datetime.date(int(year.group()), number, 1)
    return None


def _number(value) -> Decimal | None:
    if value is None or isinstance(value, str):
        try:
            return Decimal(value.replace(" ", "").replace(",", ".")) if value and value.strip() else None
        except InvalidOperation:
            return None
    return Decimal(str(value))


def _text(value) -> str:
    return " ".join(str(value).split()) if value is not None else ""


@dataclass
class Loaded:
    compensation: Compensation
    file_total: Decimal | None
    file_with_vat: Decimal | None

    @property
    def differs(self) -> bool:
        return self.file_total is not None and abs(self.compensation.total - self.file_total) >= TOLERANCE


@dataclass
class CompensationImport:
    month: datetime.date
    loaded: list = field(default_factory=list)
    saved: bool = False

    @property
    def unmatched(self) -> list:
        return [item for item in self.loaded if item.compensation.company_id is None]

    @property
    def differences(self) -> list:
        return [item for item in self.loaded if item.differs]


def companies() -> dict:
    """{normal name: company}: those with a «Фин оборот» code first, then the aliases, then the rest (a duplicate
    made from another program shouldn't win over the firm the reports know)."""
    found = {}
    rest = []
    for company in Company.objects.filter(is_own=False).select_related("parent"):
        if company.fin_code is not None:
            found.setdefault(normal(company.name), company)
        else:
            rest.append(company)
    for alias in CompanyAlias.objects.select_related("company"):
        found.setdefault(normal(alias.name), alias.company)
    for company in rest:
        found.setdefault(normal(company.name), company)
    return found


def remember(name: str, company: Company):
    """A name in the file chosen for a company: found by it next month."""
    if name and normal(name) != normal(company.name) and not CompanyAlias.objects.filter(name=name).exists():
        CompanyAlias.objects.create(name=name[:255], company=company, source=_("Compensations"))


def _read(file):
    try:
        workbook = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # not a readable .xlsx
        raise HandbookError(_("The file is not a readable .xlsx workbook.")) from error
    try:
        sheet = workbook[SHEET] if SHEET in workbook.sheetnames else workbook.worksheets[0]
        rows = [tuple(row) for row in sheet.iter_rows(values_only=True)]
    finally:
        workbook.close()
    for start, heading in enumerate(rows):
        texts = [_text(value).lower() for value in heading]
        if "название фирмы" in texts and any(text.startswith("компенсация-1") for text in texts):
            return rows, start, texts
    raise HandbookError(_("No compensation table in the file: a row with «Название фирмы» and «Компенсация-1 зп»."))


def _columns(texts: list, names: dict, after: int = 0, before: int | None = None) -> dict:
    found = {}
    for index, text in enumerate(texts[after:before], start=after):
        key = names.get(text)
        if key and key not in found:
            found[key] = index
    return found


def load(file, month: datetime.date, user=None, dry_run: bool = False) -> CompensationImport:
    rows, start, texts = _read(file)
    firm_from = texts.index("организация") if "организация" in texts else texts.index("название фирмы") - 1
    firm = _columns(texts, FIRM, after=firm_from)
    agent = _columns(texts, AGENT, before=firm_from)
    agent.setdefault("zone", agent.get("region", 0) + 1)

    def cell(row, columns, key):
        index = columns.get(key)
        return row[index] if index is not None and index < len(row) else None

    agents: dict[str, list] = {}
    if "region" in agent:
        for row in rows[start + 1 :]:
            region, zone = _text(cell(row, agent, "region")), _text(cell(row, agent, "zone"))
            name = _text(cell(row, agent, "name"))
            name = "" if name == "0" else name  # a vacant zone: its sales still count
            if region and (zone or name):
                salary, sales = _number(cell(row, agent, "salary")), _number(cell(row, agent, "sales"))
                agents.setdefault(region, []).append((zone, name, salary or ZERO, sales or ZERO))

    firms = []
    for row in rows[start + 1 :]:
        region, name = _text(cell(row, firm, "region")), _text(cell(row, firm, "name"))
        if region.lower() == "организация" or not region and not name:
            break  # the OMD table under it, or the end
        if region and name:
            firms.append(row)

    result = CompensationImport(month=month.replace(day=1))
    known = companies()
    with transaction.atomic():
        Compensation.objects.filter(month=result.month).delete()
        for row in firms:
            region, name = _text(cell(row, firm, "region")), _text(cell(row, firm, "name"))
            share = _number(cell(row, firm, "share")) or ZERO
            compensation = Compensation.objects.create(
                month=result.month, region=region[:100], name=name[:255], company=known.get(normal(name)),
                share=(share * 100 if share <= 1 else share).quantize(Decimal("0.01")),
                omd=_number(cell(row, firm, "omd")) or ZERO, promotions=_number(cell(row, firm, "promotions")) or ZERO,
                defects=_number(cell(row, firm, "defects")) or ZERO, created_by=user,
            )  # fmt: skip
            lines = agents.pop(region, [])  # a region's agents are its first distributor's
            CompensationAgent.objects.bulk_create(
                CompensationAgent(
                    compensation=compensation, zone=zone[:100], name=agent_name[:255], salary=salary, sales=sales
                )  # fmt: skip
                for zone, agent_name, salary, sales in lines
            )
            salaries, sales = _number(cell(row, firm, "salaries")), _number(cell(row, firm, "sales"))
            if salaries is not None and abs(salaries - sum((line[2] for line in lines), ZERO)) >= TOLERANCE:
                compensation.salaries_typed = salaries
            if abs((sales or ZERO) - sum((line[3] for line in lines), ZERO)) >= TOLERANCE or not lines:
                compensation.sales_typed = sales or ZERO
                if salaries is None or not lines:
                    compensation.salaries_typed = salaries or ZERO
            compensation.save()
            result.loaded.append(Loaded(compensation, _number(cell(row, firm, "total")),
                                        _number(cell(row, firm, "with_vat"))))  # fmt: skip
        if dry_run:
            transaction.set_rollback(True)
        else:
            result.saved = True
    return result


@dataclass
class Check:
    """A distributor's compensation for the month beside its «Услуги» in «Дт-Кт» (1C)."""

    compensation: Compensation
    usd: Decimal | None  # with VAT, at the month's last rate
    row: object = None  # its DtKtRow
    services: Decimal = ZERO  # its «Услуги» credit less debit, USD

    @property
    def difference(self) -> Decimal | None:
        return None if self.usd is None or self.row is None else self.usd - self.services


def check(month: datetime.date, report=None) -> tuple[list[Check], Decimal | None]:
    """The month's compensations with their «Дт-Кт» services, and the rate used."""
    from . import dtkt

    month = month.replace(day=1)
    rate = Rates().on(month_span(month)[1])
    found = list(Compensation.objects.filter(month=month).select_related("company__parent").prefetch_related("agents"))
    lines = {}
    if found:
        for line in (report or dtkt.build(month)).lines:
            if line.row.company_code is not None:
                lines.setdefault(line.row.company_code, line)
    checks = []
    for compensation in found:
        company = compensation.company
        code = (
            None if company is None else (company.fin_code if company.fin_code is not None else company.head.fin_code)
        )
        line = lines.get(code) if code is not None else None
        item = Check(compensation, compensation.with_vat / rate if rate else None)
        if line is not None:
            item.row = line.row
            item.services = line.credit[EntryKind.SERVICES] - line.debit[EntryKind.SERVICES]
        checks.append(item)
    return checks, rate
