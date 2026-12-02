"""What staff owe the company — the debt ledger (DebtEntry): loans given and repayments, each dated, by whom, how.

* Typed on the page: a loan (a new borrower, or more to one who owes), a repayment in cash or by bank.
* Brought by the month's payroll: each person's «Рассрочка» deduction is a repayment from the salary, dated the
  month's last day (loading the month again replaces them).
* The first time a person appears on the workbook's «Долг» sheet with no ledger of their own, what they owed when the
  month began becomes their opening: the sheet's start less what it records repaid before the month («Дебит» and the
  month columns), plus «Кредит». The month's own repayment comes from the payroll's deduction, or else the sheet.

A repayment with nothing owed shows as a debt below zero: the loan behind it has to be entered.
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

ZERO = Decimal(0)


def _end(month: datetime.date) -> datetime.date:
    return (month.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)


@dataclass
class Row:
    employee: object
    opening: Decimal = ZERO
    loans: Decimal = ZERO
    from_salary: Decimal = ZERO
    other_repaid: Decimal = ZERO
    entries: list = field(default_factory=list)  # the month's

    @property
    def closing(self) -> Decimal:
        return self.opening + self.loans - self.from_salary - self.other_repaid

    @property
    def status(self) -> str:
        """owes, overpaid (a repayment with no loan entered), settled (paid off this month), clear."""
        if self.closing > 0:
            return "owes"
        if self.closing < 0:
            return "overpaid"
        return "settled" if self.entries else "clear"


def month_view(month: datetime.date) -> list[Row]:
    """Everyone with a ledger: owed when the month began, lent and repaid in it, owed at its end."""
    from .models import DebtEntry

    start, end = month, _end(month)
    rows = {}
    for entry in DebtEntry.objects.filter(date__lte=end).select_related("employee", "created_by", "payroll"):
        row = rows.setdefault(entry.employee_id, Row(entry.employee))
        if entry.date < start:
            row.opening += entry.signed
            continue
        row.entries.append(entry)
        if entry.kind == DebtEntry.Kind.REPAYMENT:
            if entry.method == DebtEntry.Method.SALARY:
                row.from_salary += entry.amount
            else:
                row.other_repaid += entry.amount
        elif entry.kind == DebtEntry.Kind.LOAN:
            row.loans += entry.amount
        else:  # an opening dated in the month: what was owed when it began
            row.opening += entry.amount
    found = [row for row in rows.values() if row.opening or row.entries]
    order = {"overpaid": 0, "owes": 1, "settled": 2, "clear": 3}
    found.sort(key=lambda row: (order[row.status], -row.closing, row.employee.name))
    return found


def history(employee) -> list[tuple]:
    """[(entry, balance after it)] of one person, oldest first."""
    balance = ZERO
    found = []
    for entry in employee.debt_entries.select_related("created_by", "payroll"):
        balance += entry.signed
        found.append((entry, balance))
    return found


def balance_of(employee, on: datetime.date | None = None) -> Decimal:
    entries = employee.debt_entries.all()
    if on is not None:
        entries = entries.filter(date__lte=on)
    return sum((entry.signed for entry in entries), ZERO)


def from_payroll(payroll, book, employees: dict, user=None) -> None:
    """The month's payroll into the ledger: the openings of new borrowers from «Долг», the salary deductions."""
    from .importer import key
    from .models import DebtEntry

    month, end = payroll.month, _end(payroll.month)
    DebtEntry.objects.filter(payroll=payroll).delete()
    deducted = defaultdict(lambda: ZERO)
    for line in book.lines:
        if line.get("installment"):
            deducted[key(line["name"])] += line["installment"]
    with_ledger = set(DebtEntry.objects.values_list("employee_id", flat=True))
    month_key = f"{month:%Y-%m}"
    entries = []
    for item in book.debts:
        employee = employees.get(key(item["name"]))
        if employee is None or employee.pk in with_ledger:
            continue
        repaid_before = sum((Decimal(amount) for when, amount in item["repayments"].items() if when < month_key), ZERO)
        opening = (item["opening"] or ZERO) - (item["debit"] or ZERO) + (item["credit"] or ZERO) - repaid_before
        if opening:
            entries.append(DebtEntry(employee=employee, date=month, kind=DebtEntry.Kind.OPENING, amount=opening,
                                     note="Из листа «Долг» ведомости", payroll=payroll, created_by=user))  # fmt: skip
        this_month = item["repayments"].get(month_key)
        if this_month and not deducted.get(key(item["name"])):
            deducted[key(item["name"])] = Decimal(this_month)
        with_ledger.add(employee.pk)
    for name_key, amount in deducted.items():
        employee = employees.get(name_key)
        if employee is not None and amount:
            entries.append(DebtEntry(employee=employee, date=end, kind=DebtEntry.Kind.REPAYMENT, amount=amount,
                                     method=DebtEntry.Method.SALARY, note="Рассрочка из ведомости", payroll=payroll,
                                     created_by=user))  # fmt: skip
    DebtEntry.objects.bulk_create(entries)
