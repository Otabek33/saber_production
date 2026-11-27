"""Company codes from the old «Фин оборот» workbook: its own code for each company (81 HAVAS FOOD, 82 OU7…).

Two sheets give them:
* «Code»: a bank statement's counterparty string ("account/INN/name") and its code, so a company is
  found by its INN, which can't be mistaken;
* «оборот»: the codes list itself, a company's name and its code (82.1, 89.2… are companies under
  the same group), found by name where no INN is known.

Codes that are not companies (110 ойлик, 113 Фин займ, 119 ОС, 149 курсовая разница…) match no
company and are left out. A company that already has a code keeps it: loading again changes nothing.
"""

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from .models import Company

FIRST_COMPANY_CODE = Decimal(81)  # in «оборот», the companies (Дт-Кт Внутр.Гр.) start here
# Codes in that part that are not a company: customs costs, salaries and their taxes, certificates, loans,
# the exchange, staff debts, fixed assets, "other local", exchange losses, balances.
NOT_COMPANIES = {Decimal(code) for code in (108, 110, 111, 112, 113, 114, 115, 119, 122, 149, 150)}
LEGAL_FORMS = re.compile(
    r"\b(ооо|ooo|mchj|мчж|сп|чп|ип|ао|ao|yatt|xususiy korxona|llc|mas.uliyati cheklangan jamiyati?|xorijiy korxona)\b"
)


def normal(name: str) -> str:
    """A company name to compare: no legal form, quotes, brackets or punctuation, lower case."""
    text = (name or "").lower().replace("ё", "е")
    text = re.sub(r"\(.*?\)", " ", text)  # "(Наманган)", "(Bi1)"
    text = LEGAL_FORMS.sub(" ", text)
    text = re.sub(r"[^\w]+", " ", text)
    return " ".join(text.split())


def as_code(value) -> Decimal | None:
    try:
        code = Decimal(str(value)).quantize(Decimal("0.1"))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return code if code >= FIRST_COMPANY_CODE and code not in NOT_COMPANIES else None


@dataclass
class Result:
    by_inn: list = field(default_factory=list)  # [(company, code)]
    by_name: list = field(default_factory=list)
    kept: list = field(default_factory=list)  # had a code already
    not_found: list = field(default_factory=list)  # [(name in Excel, code)]

    @property
    def matched(self) -> int:
        return len(self.by_inn) + len(self.by_name)


def read(workbook) -> tuple[dict, dict]:
    """({INN: code} from «Code», {normal name: (name, code)} from «оборот»)."""
    by_inn, by_name = {}, {}
    if "Code" in workbook.sheetnames:
        for row in workbook["Code"].iter_rows(min_row=2, max_col=6, values_only=True):
            text, code = (row[4] if len(row) > 4 else None), as_code(row[5] if len(row) > 5 else None)
            if not text or code is None:
                continue
            parts = str(text).split("/")
            if len(parts) >= 3 and parts[1].strip().isdigit():
                by_inn.setdefault(parts[1].strip(), code)
    if "оборот" in workbook.sheetnames:
        companies = False
        for row in workbook["оборот"].iter_rows(min_row=1, max_col=3, values_only=True):
            if row[0] and "Внутр" in str(row[0]):
                companies = True
            code = as_code(row[2]) if companies else None
            if code is not None and row[1]:
                by_name.setdefault(normal(str(row[1])), (str(row[1]).strip(), code))
    return by_inn, by_name


def load(workbook, save: bool = True) -> Result:
    """Give companies without a code their «Фин оборот» code: by INN, else by name."""
    by_inn, by_name = read(workbook)
    result = Result()
    companies = list(Company.objects.filter(is_own=False))  # our own companies have no code
    names = {}
    for company in companies:
        names.setdefault(normal(company.name), company)
        if company.short_name:
            names.setdefault(normal(company.short_name), company)
    found_names = set()
    for company in companies:
        code, how = None, None
        if company.inn and company.inn in by_inn:
            code, how = by_inn[company.inn], "inn"
        elif normal(company.name) in by_name:
            code, how = by_name[normal(company.name)][1], "name"
            found_names.add(normal(company.name))
        if code is None:
            continue
        if company.report_code is not None:
            result.kept.append((company, company.report_code))
            continue
        (result.by_inn if how == "inn" else result.by_name).append((company, code))
        if save:
            company.report_code = code
            company.save(update_fields=["report_code"])
    # Names in the list that matched no company (and no INN of theirs did either).
    coded_inns = {code for company, code in result.by_inn + result.kept}
    for key, (name, code) in sorted(by_name.items(), key=lambda item: item[1][1]):
        if key not in names and key not in found_names and code not in coded_inns:
            result.not_found.append((name, code))
    return result
