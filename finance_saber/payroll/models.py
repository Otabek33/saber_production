"""Salaries: the staff, each month's payroll and what the staff owe — kept from the month's payroll workbook
(importer.py), as the workbook keeps them:

* **Employee** — «формирование оклада»: the person, their firm (BON / DISTR), department, sector, position,
  territory, when hired, status and the last month paid. One per person, updated by each month's workbook.
* **SalaryRate** — the same sheet's monthly columns: the salary (оклад) of each month, the history.
* **PayrollMonth** — one month's workbook: its file, rate, the departments block and what the salaries row of
  «Дт-Кт» was credited with.
* **PayrollLine** — the month's sheet («10-2026»): each person's days, overtime, salary, extras, total, the advances
  and deductions, and what they receive.
* **Debt**, **Advance**, **DriverPay** — the sheets «Долг», «аванс» and «Водитель».
"""

import datetime

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

MONEY = {"max_digits": 18, "decimal_places": 2, "null": True, "blank": True}


class Employee(models.Model):
    class Status(models.TextChoices):
        WORKING = "working", _("Working")
        DISMISSED = "dismissed", _("Dismissed")

    key = models.CharField(_("key"), max_length=255, unique=True, editable=False)  # the name as matched
    name = models.CharField(_("full name"), max_length=255)
    code = models.CharField(_("code"), max_length=50, blank=True)
    hired_on = models.DateField(_("hired on"), null=True, blank=True)
    firm = models.CharField(_("firm"), max_length=20, blank=True)  # BON / DISTR
    group = models.CharField(_("department"), max_length=100, blank=True)  # Офис, бон тарговля группа, таш…
    sector = models.CharField(_("sector"), max_length=100, blank=True)  # АУП, Сбыт, Производство
    position = models.CharField(_("position"), max_length=150, blank=True)
    territory = models.CharField(_("territory"), max_length=100, blank=True)
    status = models.CharField(_("status"), max_length=10, choices=Status.choices, default=Status.WORKING)
    last_paid = models.CharField(_("last month paid"), max_length=30, blank=True)
    updated_at = models.DateTimeField(_("updated"), auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = _("employee")
        verbose_name_plural = _("employees")

    def __str__(self):
        return self.name

    @property
    def tenure(self) -> str:
        """«4 г. 3 мес.» since hired, to today."""
        if not self.hired_on:
            return ""
        today = datetime.date.today()
        months = (today.year - self.hired_on.year) * 12 + today.month - self.hired_on.month
        if today.day < self.hired_on.day:
            months -= 1
        years, months = divmod(max(months, 0), 12)
        return f"{years} г. {months} мес." if years else f"{months} мес."


class PayrollMonth(models.Model):
    month = models.DateField(_("month"), unique=True)
    file_name = models.CharField(_("file"), max_length=255, blank=True)
    rate = models.DecimalField(_("rate"), max_digits=18, decimal_places=4, null=True, blank=True)
    departments = models.JSONField(_("departments"), default=list)  # [[label, uzs, usd, counted], …] as text
    credited = models.DecimalField(_("credited, USD"), **MONEY)
    dtkt_row = models.ForeignKey(
        "settlements.DtKtRow", models.SET_NULL, null=True, blank=True, related_name="payrolls",
        verbose_name=_("«Дт-Кт» row"),
    )  # fmt: skip
    loaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name="+", verbose_name=_("loaded by")
    )
    loaded_at = models.DateTimeField(_("loaded"), auto_now=True)

    class Meta:
        ordering = ["-month"]
        verbose_name = _("payroll month")
        verbose_name_plural = _("payroll months")

    def __str__(self):
        return f"{self.month:%m.%Y}"


class SalaryRate(models.Model):
    employee = models.ForeignKey(Employee, models.CASCADE, related_name="rates", verbose_name=_("employee"))
    month = models.DateField(_("month"))
    amount = models.DecimalField(_("salary"), max_digits=18, decimal_places=2)

    class Meta:
        ordering = ["month"]
        constraints = [models.UniqueConstraint(fields=["employee", "month"], name="salary_rate_unique")]
        verbose_name = _("monthly salary")
        verbose_name_plural = _("monthly salaries")

    def __str__(self):
        return f"{self.employee} {self.month:%m.%Y}: {self.amount}"


class PayrollLine(models.Model):
    payroll = models.ForeignKey(PayrollMonth, models.CASCADE, related_name="lines", verbose_name=_("payroll"))
    employee = models.ForeignKey(Employee, models.PROTECT, related_name="lines", verbose_name=_("employee"))
    number = models.PositiveIntegerField(_("no."), default=0)
    group = models.CharField(_("department"), max_length=100, blank=True)
    sector = models.CharField(_("sector"), max_length=100, blank=True)
    position = models.CharField(_("position"), max_length=150, blank=True)
    overtime_hours = models.DecimalField(_("overtime, hours"), **MONEY)
    days = models.DecimalField(_("days"), **MONEY)
    salary = models.DecimalField(_("salary"), **MONEY)
    per_day = models.DecimalField(_("per day"), **MONEY)
    per_hour = models.DecimalField(_("per hour"), **MONEY)
    overtime = models.DecimalField(_("overtime pay"), **MONEY)
    extra = models.DecimalField(_("extra pay"), **MONEY)
    total = models.DecimalField(_("total"), **MONEY)
    has_card = models.BooleanField(_("payroll card"), default=False)
    advance_bank = models.DecimalField(_("advance, bank account"), **MONEY)
    advance_card = models.DecimalField(_("advance, card"), **MONEY)
    to_card = models.DecimalField(_("salary to the card"), **MONEY)
    alimony = models.DecimalField(_("alimony"), **MONEY)
    advance_cash = models.DecimalField(_("advance, cash desk"), **MONEY)
    installment = models.DecimalField(_("installment"), **MONEY)
    fines = models.DecimalField(_("fines"), **MONEY)
    cash = models.DecimalField(_("salary in cash"), **MONEY)
    to_receive = models.DecimalField(_("to receive"), **MONEY)
    paid = models.DecimalField(_("paid out"), **MONEY)

    class Meta:
        ordering = ["number", "pk"]
        verbose_name = _("payroll line")
        verbose_name_plural = _("payroll lines")

    def __str__(self):
        return f"{self.payroll} {self.employee}"

    @property
    def deductions(self):
        """What came off the total before the cash: advances, alimony, installments, fines."""
        from decimal import Decimal

        parts = (self.advance_bank, self.advance_card, self.alimony, self.advance_cash, self.installment, self.fines)
        return sum((part or Decimal(0) for part in parts), Decimal(0))


class Debt(models.Model):
    payroll = models.ForeignKey(PayrollMonth, models.CASCADE, related_name="debts", verbose_name=_("payroll"))
    employee = models.ForeignKey(Employee, models.SET_NULL, null=True, blank=True, related_name="debts",
                                 verbose_name=_("employee"))  # fmt: skip
    name = models.CharField(_("full name"), max_length=255)
    opening = models.DecimalField(_("at the start"), **MONEY)
    debit = models.DecimalField(_("debit"), **MONEY)
    credit = models.DecimalField(_("credit"), **MONEY)
    repayments = models.JSONField(_("repaid by month"), default=dict)  # {"2026-03": "1000000", …}
    closing = models.DecimalField(_("at the end"), **MONEY)

    class Meta:
        ordering = ["name"]
        verbose_name = _("staff debt")
        verbose_name_plural = _("staff debts")

    def __str__(self):
        return f"{self.payroll} {self.name}"


class Advance(models.Model):
    payroll = models.ForeignKey(PayrollMonth, models.CASCADE, related_name="advances", verbose_name=_("payroll"))
    employee = models.ForeignKey(Employee, models.SET_NULL, null=True, blank=True, related_name="advances",
                                 verbose_name=_("employee"))  # fmt: skip
    name = models.CharField(_("full name"), max_length=255)
    amount = models.DecimalField(_("amount"), **MONEY)

    class Meta:
        verbose_name = _("advance")
        verbose_name_plural = _("advances")

    def __str__(self):
        return f"{self.payroll} {self.name}"


class DriverPay(models.Model):
    payroll = models.ForeignKey(PayrollMonth, models.CASCADE, related_name="drivers", verbose_name=_("payroll"))
    employee = models.ForeignKey(Employee, models.SET_NULL, null=True, blank=True, related_name="driver_pay",
                                 verbose_name=_("employee"))  # fmt: skip
    name = models.CharField(_("full name"), max_length=255)
    sales = models.DecimalField(_("sales delivered"), **MONEY)
    bonus = models.DecimalField(_("bonus, %"), **MONEY)
    fixed = models.DecimalField(_("fixed pay"), **MONEY)
    total = models.DecimalField(_("total"), **MONEY)

    class Meta:
        verbose_name = _("driver's pay")
        verbose_name_plural = _("drivers' pay")

    def __str__(self):
        return f"{self.payroll} {self.name}"


class DebtEntry(models.Model):
    """A movement of what a person owes the company — the debt ledger: the opening (from the workbook's «Долг» the
    first time), a loan given, a repayment (taken from the salary — the payroll's «Рассрочка» — or paid in cash or by
    bank). What a person owes on a day is the opening and the loans less the repayments up to it."""

    class Kind(models.TextChoices):
        OPENING = "opening", _("Opening balance")
        LOAN = "loan", _("Loan given")
        REPAYMENT = "repayment", _("Repayment")

    class Method(models.TextChoices):
        SALARY = "salary", _("From the salary")
        CASH = "cash", _("Cash")
        BANK = "bank", _("Bank")
        OTHER = "other", _("Other")

    employee = models.ForeignKey(Employee, models.PROTECT, related_name="debt_entries", verbose_name=_("employee"))
    date = models.DateField(_("date"))
    kind = models.CharField(_("kind"), max_length=10, choices=Kind.choices)
    amount = models.DecimalField(_("amount"), max_digits=18, decimal_places=2)
    method = models.CharField(_("how"), max_length=10, choices=Method.choices, blank=True)
    note = models.CharField(_("note"), max_length=255, blank=True)
    payroll = models.ForeignKey(PayrollMonth, models.CASCADE, null=True, blank=True, related_name="debt_entries",
                                verbose_name=_("from the payroll"))  # fmt: skip
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name="+", verbose_name=_("by")
    )
    created_at = models.DateTimeField(_("created"), auto_now_add=True)

    class Meta:
        ordering = ["date", "pk"]
        verbose_name = _("debt entry")
        verbose_name_plural = _("debt entries")

    def __str__(self):
        return f"{self.employee} {self.date:%d.%m.%Y} {self.get_kind_display()} {self.amount}"

    @property
    def signed(self):
        """What it does to the balance: up for an opening and a loan, down for a repayment."""
        return -self.amount if self.kind == self.Kind.REPAYMENT else self.amount

    @property
    def manual(self) -> bool:
        """Typed on the page (not brought by a payroll): it may be deleted."""
        return self.payroll_id is None
