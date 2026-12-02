"""The month's payroll workbook (``10-2026 …xlsx``) into the system — every sheet it has, and the salaries row of
«Дт-Кт» credited with the month's payroll:

* «формирование оклада» — the staff: name, code, hired on, firm (BON / DISTR), department, sector, position,
  territory, status, the last month paid, and the salary (оклад) of each month in its month columns (the last one is
  the workbook's month). Beside the staff list, the departments block: each department's payroll in UZS («ИТОГО») and
  USD («В долларах»). BON's departments are what this company pays: their dollars together are the month's salaries,
  credited to the salaries row («Услуги»). «Регион» is the distributors' bonus reimbursement: shown, not counted.
* the month's sheet («10-2026») — each person's overtime hours, days, salary, per day and per hour, overtime and extra
  pay, total, card, the advances (bank account, card, cash desk), alimony, installments, fines, cash, to receive and
  paid out.
* «Долг» — what staff owe: at the start, debit, credit, repaid by month, at the end.
* «аванс» — the advances of the month. «Водитель» — the drivers' sales delivered, bonus, fixed pay and total.

Each person is one Employee, matched by name (case, spaces and apostrophes aside), updated by every month's workbook.
Loading a month again replaces that month; a closed month is refused (the period lock on «Дт-Кт»).
"""

import datetime
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

ZERO = Decimal(0)
CENT = Decimal("0.01")
STAFF_SHEET = "формирование оклада"
NOT_SALARIES = {"регион"}  # the distributors' bonus reimbursement (with VAT): not the company's payroll
MONTHS = {"январь": 1, "февраль": 2, "март": 3, "апрель": 4, "май": 5, "июнь": 6, "июль": 7, "август": 8,
          "сентябрь": 9, "октябрь": 10, "ноябрь": 11, "декабрь": 12}  # fmt: skip
# The month's sheet: column → field (0-based, A = 0)
LINE_COLUMNS = {
    6: "overtime_hours", 7: "days", 8: "salary", 9: "per_day", 10: "per_hour", 11: "overtime", 12: "extra",
    13: "total", 15: "advance_bank", 16: "advance_card", 17: "to_card", 18: "alimony", 19: "advance_cash",
    20: "installment", 21: "fines", 22: "cash", 23: "to_receive", 24: "paid",
}  # fmt: skip


class PayrollError(ValueError):
    pass


def key(name) -> str:
    """A person's name as matched: case, spaces and the kinds of apostrophe aside."""
    text = re.sub(r"[‘’ʻʼ`´]", "'", str(name or ""))
    return re.sub(r"\s+", " ", text).strip().casefold()


def _text(value) -> str:
    return re.sub(r"\s+", " ", str(value)).strip() if value not in (None, "") else ""


def _number(value) -> Decimal | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return Decimal(str(value))
    return None


def _money(value) -> Decimal | None:
    number = _number(value)
    return None if number is None else number.quantize(CENT, ROUND_HALF_UP)


def _cell(row, index):
    return row[index] if index < len(row) else None


@dataclass
class Department:
    label: str
    uzs: Decimal
    usd: Decimal
    counted: bool


@dataclass
class Person:
    name: str
    code: str = ""
    hired_on: datetime.date | None = None
    firm: str = ""
    group: str = ""
    sector: str = ""
    position: str = ""
    territory: str = ""
    status: str = ""
    last_paid: str = ""
    rates: dict = field(default_factory=dict)  # {month: amount}


@dataclass
class Workbook:
    month: datetime.date | None
    file_name: str = ""
    rate: Decimal | None = None
    departments: list = field(default_factory=list)
    staff: list = field(default_factory=list)  # Person
    lines: list = field(default_factory=list)  # dict: name, number, group, sector, position, has_card, the fields
    debts: list = field(default_factory=list)  # dict: name, opening, debit, credit, repayments, closing
    advances: list = field(default_factory=list)  # dict: name, amount
    drivers: list = field(default_factory=list)  # dict: name, sales, bonus, fixed, total

    @property
    def total(self) -> Decimal:
        return sum((department.usd for department in self.departments if department.counted), ZERO)

    @property
    def total_uzs(self) -> Decimal:
        return sum((department.uzs for department in self.departments if department.counted), ZERO)

    @property
    def credit_rate(self) -> Decimal | None:
        return (self.total_uzs / self.total).quantize(Decimal("0.0001")) if self.total else None

    @property
    def breakdown(self) -> str:
        """«Офис 12 980,00; Склад …» — the note the row's entry keeps."""
        return "; ".join(f"{department.label} {department.usd:,.2f}".replace(",", " ").replace(".", ",")
                         for department in self.departments if department.counted)  # fmt: skip

    @property
    def working(self) -> int:
        return sum(1 for person in self.staff if key(person.status) != "уволен")


def _sheet(book, *names):
    wanted = {key(name) for name in names}
    return next((book[title] for title in book.sheetnames if key(title) in wanted), None)


def _month_sheet(book):
    """The month's own sheet and its month («10-2026»)."""
    for title in book.sheetnames:
        found = re.fullmatch(r"\s*(\d{1,2})[-.](\d{4})\s*", title)
        if found:
            return book[title], datetime.date(int(found.group(2)), int(found.group(1)), 1)
    return None, None


def _departments(table) -> list:
    header = next((index for index, row in enumerate(table)
                   if any(key(cell) == "бон тарговля группа" for cell in row)
                   and any(key(cell).startswith("кол-в") for cell in row)), None)  # fmt: skip
    if header is None:
        raise PayrollError("No departments block (with «Бон тарговля группа») on «формирование оклада».")
    labels = table[header]
    shop = next(index for index, cell in enumerate(labels) if key(cell) == "бон тарговля группа")
    start = max((index for index in range(shop) if key(labels[index]) == "distr"), default=-1) + 1
    end = next((index for index in range(shop, len(labels)) if key(labels[index]).startswith("кол-в")), len(labels))
    total_row = usd_row = None
    for index in range(header + 1, min(header + 12, len(table))):
        row = table[index]
        if any(key(cell) == "итого" for cell in row[:start]):
            total_row = row
        if any(key(cell).startswith("в долларах") for cell in row[:start]):
            usd_row = row
    if total_row is None or usd_row is None:
        raise PayrollError("No «ИТОГО» and «В долларах» rows under the departments block.")
    found = []
    for index in range(start, end):
        label = _text(labels[index])
        if label:
            usd = (_number(_cell(usd_row, index)) or ZERO).quantize(CENT, ROUND_HALF_UP)
            found.append(
                Department(label, _number(_cell(total_row, index)) or ZERO, usd, key(label) not in NOT_SALARIES)
            )
    if not found:
        raise PayrollError("The departments block is empty.")
    return found


def _staff(table, month: datetime.date | None) -> list:
    """The staff list: rows with a number and a name; the month columns from «Декабрь» to the workbook's month."""
    header = next((row for row in table[:6] if any(key(cell) == "ф.и.о" for cell in row)), None)
    columns = {}  # {column: month}
    if header is not None and month is not None:
        named = [(index, MONTHS[key(cell)]) for index, cell in enumerate(header) if key(cell) in MONTHS]
        current = month
        for index, number in reversed(named):  # the last month column is the workbook's month; back from it
            while current.month != number:
                current = (current - datetime.timedelta(days=1)).replace(day=1)
            columns[index] = current
            current = (current - datetime.timedelta(days=1)).replace(day=1)
    staff = []
    for row in table:
        name = _text(_cell(row, 1))
        if not isinstance(_cell(row, 0), int | float) or not name:
            continue
        hired = _cell(row, 3)
        hired = hired.date() if isinstance(hired, datetime.datetime) else None
        person = Person(
            name=name, code=_text(_cell(row, 2)), hired_on=hired,
            firm=_text(_cell(row, 4)), group=_text(_cell(row, 5)), sector=_text(_cell(row, 6)),
            position=_text(_cell(row, 7)), territory=_text(_cell(row, 9)), status=_text(_cell(row, 28)),
            last_paid=_text(_cell(row, 29)),
        )  # fmt: skip
        for index, when in columns.items():
            amount = _money(_cell(row, index))
            if amount:
                person.rates[when] = amount
        staff.append(person)
    return staff


def _lines(sheet) -> tuple[list, Decimal | None]:
    table = [list(row) for row in sheet.iter_rows(values_only=True)]
    rate = _number(_cell(table[0], 0)) if table else None
    lines = []
    for row in table:
        name = _text(_cell(row, 1))
        if not isinstance(_cell(row, 0), int | float) or not name:
            continue
        line = {"name": name, "number": int(_cell(row, 0)), "group": _text(_cell(row, 2)),
                "sector": _text(_cell(row, 4)), "position": _text(_cell(row, 5)),
                "has_card": key(_cell(row, 14)) == "есть"}  # fmt: skip
        for index, name_of in LINE_COLUMNS.items():
            line[name_of] = _money(_cell(row, index))
        lines.append(line)
    return lines, rate


def _debts(sheet, month: datetime.date | None) -> list:
    table = [list(row) for row in sheet.iter_rows(values_only=True)]
    if not table:
        return []
    header = table[0]
    columns = {}
    named = [(index, MONTHS[key(cell)]) for index, cell in enumerate(header) if key(cell) in MONTHS]
    current = month
    for index, number in reversed(named):
        if current is None:
            break
        while current.month != number:
            current = (current - datetime.timedelta(days=1)).replace(day=1)
        columns[index] = current
        current = (current - datetime.timedelta(days=1)).replace(day=1)
    closing = next((index for index, cell in enumerate(header) if key(cell) == "на конец"), None)
    found = []
    for row in table[1:]:
        name = _text(_cell(row, 1))
        if not isinstance(_cell(row, 0), int | float) or not name:
            continue
        repayments = {f"{when:%Y-%m}": str(_money(_cell(row, index))) for index, when in columns.items()
                      if _money(_cell(row, index))}  # fmt: skip
        found.append({"name": name, "opening": _money(_cell(row, 2)), "debit": _money(_cell(row, 3)),
                      "credit": _money(_cell(row, 4)), "repayments": repayments,
                      "closing": _money(_cell(row, closing)) if closing is not None else None})  # fmt: skip
    return found


def _advances(sheet) -> list:
    found = []
    for row in sheet.iter_rows(values_only=True):
        name = _text(_cell(row, 1))
        if isinstance(_cell(row, 0), int | float) and name:
            found.append({"name": name, "amount": _money(_cell(row, 3))})
    return found


def _drivers(sheet) -> list:
    table = [list(row) for row in sheet.iter_rows(values_only=True)]
    if not table:
        return []
    names = {}
    for index, cell in enumerate(table[0]):
        if index >= 3 and _text(cell):
            if key(cell) == "итого":
                break
            names[index] = _text(cell)
    percent = next((number for number, row in enumerate(table) if key(_cell(row, 2)) == "%"), None)
    if percent is None:
        return []

    def value(offset, index):
        position = percent + offset
        return _money(_cell(table[position], index)) if 0 <= position < len(table) else None

    return [{"name": name, "sales": value(-1, index), "bonus": value(0, index), "fixed": value(1, index),
             "total": value(2, index)} for index, name in names.items()]  # fmt: skip


def read(file, file_name: str = "") -> Workbook:
    """Every sheet of the payroll workbook the system keeps."""
    import openpyxl

    try:
        book = openpyxl.load_workbook(file, read_only=True, data_only=True)
    except Exception as error:  # not a readable .xlsx
        raise PayrollError("The file is not a readable .xlsx workbook.") from error
    staff_sheet = _sheet(book, STAFF_SHEET)
    if staff_sheet is None:
        raise PayrollError("The workbook has no «формирование оклада» sheet.")
    month_sheet, month = _month_sheet(book)
    table = [list(row) for row in staff_sheet.iter_rows(values_only=True)]
    result = Workbook(month=month, file_name=file_name)
    result.departments = _departments(table[:80])
    result.staff = _staff(table, month)
    if month_sheet is not None:
        result.lines, result.rate = _lines(month_sheet)
    for title, reader in (("долг", lambda sheet: _debts(sheet, month)), ("аванс", _advances), ("водитель", _drivers)):
        sheet = _sheet(book, title)
        if sheet is not None:
            setattr(result, {"долг": "debts", "аванс": "advances", "водитель": "drivers"}[title], reader(sheet))
    result.rate = result.rate or result.credit_rate
    return result


def salaries_row():
    """The «Дт-Кт» row salaries are charged to: the one the P&L line «Зарплата» takes."""
    from finance_saber.settlements.models import DtKtRow

    return DtKtRow.objects.filter(is_active=True, expense_line__name="Зарплата").order_by("pk").first()


def load(book: Workbook, month: datetime.date, row=None, user=None):
    """Keep the month — the staff (updated), their salaries by month, the month's payroll lines, debts, advances and
    drivers' pay (replacing the month's) — and credit the salaries row's «Услуги» with the payroll's total."""
    from django.db import transaction

    from finance_saber.production import periods
    from finance_saber.settlements.models import DtKtEntry, EntryKind

    from .models import Advance, Debt, DriverPay, Employee, PayrollLine, PayrollMonth, SalaryRate

    periods.check(month)  # a closed month keeps its payroll (bulk_create sends no signals)
    employees = {employee.key: employee for employee in Employee.objects.all()}

    def employee_of(name, **details):
        found = employees.get(key(name))
        if found is None:
            found = Employee.objects.create(key=key(name), name=name, **{k: v for k, v in details.items() if v})
            employees[found.key] = found
        return found

    with transaction.atomic():
        for person in book.staff:  # the staff, as this workbook has them
            employee = employee_of(person.name)
            employee.name = person.name
            for name in ("code", "firm", "group", "sector", "position", "territory", "last_paid"):
                value = getattr(person, name)
                if value:
                    setattr(employee, name, value[:150])
            if person.hired_on:
                employee.hired_on = person.hired_on
            if person.status:
                employee.status = (
                    Employee.Status.DISMISSED if key(person.status) == "уволен" else Employee.Status.WORKING
                )
            employee.save()
            for when, amount in person.rates.items():
                SalaryRate.objects.update_or_create(employee=employee, month=when, defaults={"amount": amount})
        payroll, _created = PayrollMonth.objects.update_or_create(month=month, defaults={
            "file_name": book.file_name[:255], "rate": book.rate,
            "departments": [[d.label, str(d.uzs), str(d.usd), d.counted] for d in book.departments],
            "credited": book.total if row is not None else None, "dtkt_row": row, "loaded_by": user,
        })  # fmt: skip
        payroll.lines.all().delete()
        payroll.debts.all().delete()
        payroll.advances.all().delete()
        payroll.drivers.all().delete()
        PayrollLine.objects.bulk_create(
            PayrollLine(payroll=payroll, employee=employee_of(line["name"], group=line["group"], sector=line["sector"],
                                                              position=line["position"]),
                        **{name: value for name, value in line.items() if name != "name"})
            for line in book.lines
        )  # fmt: skip
        Debt.objects.bulk_create(Debt(payroll=payroll, employee=employees.get(key(item["name"])), **item)
                                 for item in book.debts)  # fmt: skip
        Advance.objects.bulk_create(Advance(payroll=payroll, employee=employees.get(key(item["name"])), **item)
                                    for item in book.advances)  # fmt: skip
        DriverPay.objects.bulk_create(DriverPay(payroll=payroll, employee=employees.get(key(item["name"])), **item)
                                      for item in book.drivers)  # fmt: skip
        from . import debts

        debts.from_payroll(payroll, book, employees, user)  # «Рассрочка» repays debts; «Долг» opens new borrowers
        if row is not None:
            DtKtEntry.objects.update_or_create(
                row=row, month=month, kind=EntryKind.SERVICES,
                defaults={"credit": book.total, "debit": ZERO, "note": f"Ведомость зарплаты: {book.breakdown}"[:255],
                          "from_workbook": False, "created_by": user},
            )  # fmt: skip
    return payroll
