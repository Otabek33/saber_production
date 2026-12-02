"""Report lines: the lines of the financial reports (ОФР, the expenses report, the balance sheet).

Every cash-book category is linked to one line (cashbook.Category.report_line), and so is every
supplier bill (purchases.Bill.report_line), so each operation lands on a report line without being
classified again. A line's section says where it goes:

* the P&L sections (expenses included in production cost, selling, administrative, other operating,
  financial, taxes, other income) make the expenses report and the ОФР;
* the balance sections (customers and group companies, suppliers and import, the founders' capital,
  fixed assets, loans, transfers between our own accounts) are movements of money that aren't income
  or expense: they show apart, so the cash still adds up, and feed the balance sheet later.

``code`` is the line's code in the old Excel workbooks («Фин оборот», «оборот»), kept so their rows
can be loaded onto the right line. Lines are edited on the «Статьи отчётности» page.
"""

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy


class Section(models.TextChoices):
    PRODUCTION = "production", _("Production expenses (in the cost of goods)")
    SELLING = "selling", _("Selling expenses")
    ADMIN = "admin", _("Administrative expenses")
    OTHER = "other", _("Other operating expenses")
    FINANCIAL = "financial", _("Financial expenses")
    TAX = "tax", _("Taxes")
    OTHER_INCOME = "other_income", _("Other income")
    PARTNERS = "partners", _("Customers and group companies")
    SUPPLIERS = "suppliers", _("Suppliers and import")
    EQUITY = "equity", _("Founders' capital and dividends")
    ASSETS = "assets", _("Fixed assets and construction")
    LOANS = "loans", _("Loans")
    TRANSFER = "transfer", pgettext_lazy("report section", "Transfers between our accounts")
    # «Дт-Кт прочие» of «Фин оборот»: salaries and their taxes paid, staff debts, loans, customs paid…
    SETTLEMENTS = "settlements", _("Other settlements")


# The P&L: expenses, then income. The rest are balance movements.
EXPENSE_SECTIONS = (Section.PRODUCTION, Section.SELLING, Section.ADMIN, Section.OTHER, Section.FINANCIAL, Section.TAX)
INCOME_SECTIONS = (Section.OTHER_INCOME,)
PNL_SECTIONS = EXPENSE_SECTIONS + INCOME_SECTIONS


class ReportLine(models.Model):
    section = models.CharField(_("section"), max_length=12, choices=Section.choices)
    group = models.CharField(
        _("group"), max_length=100, blank=True, help_text=_("A heading within the section, e.g. «Зарплата».")
    )
    name = models.CharField(_("name"), max_length=150)
    code = models.PositiveIntegerField(
        _("Excel code"),
        null=True,
        blank=True,
        unique=True,
        help_text=_("The line's code in «Фин оборот», for loading its rows. Empty: none."),
    )
    position = models.PositiveSmallIntegerField(_("position"), default=0, help_text=_("Order in the report."))
    # Counted as charged, not as paid (salaries, taxes, depreciation): the month's expense is its accruals;
    # money paid on it settles what was charged and shows as a balance movement, never as a second expense.
    accrual = models.BooleanField(
        _("counted as charged"),
        default=False,
        help_text=_("The expense is what is charged for the month (Начисления); payments settle it."),
    )
    with_vat = models.BooleanField(
        _("paid with VAT"), default=False,
        help_text=_("Its bank payments include 12 % VAT, offset: the P&L counts them without it (as «Расходы» does)."),
    )  # fmt: skip
    is_active = models.BooleanField(_("active"), default=True)

    class Meta:
        ordering = ["position", "name"]
        verbose_name = _("report line")
        verbose_name_plural = _("report lines")
        constraints = [models.UniqueConstraint(fields=["section", "name"], name="unique_report_line_per_section")]
        permissions = [
            ("edit_balance", _("Can type balance sheet figures and the «ОС» register")),
            ("load_workbooks", _("Can load the balance workbook, «Срав.таб» and «Свод»")),
            ("close_month", _("Can close and reopen a month")),
        ]

    def __str__(self):
        return f"{self.code} · {self.name}" if self.code else self.name

    @property
    def is_pnl(self) -> bool:
        return self.section in PNL_SECTIONS


class Accrual(models.Model):
    """A month's charge on a report line that isn't a payment: salaries charged, VAT and excise due…

    The old workbook's «ПРОЧИЕ» column for these lines (payroll from FIS, taxes from Дт-Кт).
    One figure per line and month; in USD, or in UZS at its rate. No longer entered (the page was removed: such
    charges come from «Дт-Кт»); figures entered before still count.
    """

    class Currency(models.TextChoices):
        UZS = "UZS", "UZS"
        USD = "USD", "USD"

    month = models.DateField(_("month"), db_index=True, help_text=_("The first day of the month."))
    line = models.ForeignKey(ReportLine, models.PROTECT, related_name="accruals", verbose_name=_("report line"))
    amount = models.DecimalField(_("amount"), max_digits=18, decimal_places=2)
    currency = models.CharField(_("currency"), max_length=3, choices=Currency.choices, default=Currency.UZS)
    rate = models.DecimalField(
        _("exchange rate"), max_digits=12, decimal_places=2, null=True, blank=True,
        help_text=_("UZS per USD; empty: the rate of the month's last day."),
    )  # fmt: skip
    note = models.CharField(_("note"), max_length=255, blank=True)
    created_by = models.ForeignKey(
        "users.User", models.PROTECT, null=True, blank=True, related_name="+", verbose_name=_("created by")
    )
    updated_at = models.DateTimeField(_("updated"), auto_now=True)

    class Meta:
        ordering = ["month", "line__position"]
        verbose_name = _("accrual")
        verbose_name_plural = _("accruals")
        constraints = [models.UniqueConstraint(fields=["month", "line"], name="one_accrual_per_line_and_month")]

    def __str__(self):
        return f"{self.month:%m.%Y} {self.line.name} {self.amount} {self.currency}"


class BalanceInput(models.Model):
    """A balance sheet figure the system has no records of, typed for a month by finance (USD): the fixed assets'
    additions and depreciation, the charter capital, spare parts, goods in transit… (reporting.balance_sheet)."""

    month = models.DateField(_("month"))
    code = models.CharField(_("line"), max_length=20)
    amount = models.DecimalField(_("amount, USD"), max_digits=18, decimal_places=2, default=0)
    note = models.CharField(_("note"), max_length=255, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name="+", verbose_name=_("updated by")
    )
    updated_at = models.DateTimeField(_("updated"), auto_now=True)

    class Meta:
        ordering = ["month", "code"]
        constraints = [models.UniqueConstraint(fields=["month", "code"], name="balance_input_once")]
        verbose_name = _("balance sheet figure")
        verbose_name_plural = _("balance sheet figures")

    def __str__(self):
        return f"{self.month:%m.%Y} {self.code}: {self.amount}"


class BalanceWorkbook(models.Model):
    """The workbook's own «Баланс» or «ОФР» for a month (loaded from «БАЛАНС»), line by line, to compare with."""

    class Form(models.TextChoices):
        BALANCE = "balance", _("Balance sheet")
        PNL = "pnl", _("Profit & loss")

    form = models.CharField(_("form"), max_length=10, choices=Form.choices, default=Form.BALANCE)
    month = models.DateField(_("month"))
    code = models.CharField(_("line"), max_length=20)
    start = models.DecimalField(_("at the start"), max_digits=18, decimal_places=2, null=True, blank=True)
    end = models.DecimalField(_("at the end"), max_digits=18, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ["month", "code"]
        constraints = [models.UniqueConstraint(fields=["form", "month", "code"], name="balance_workbook_once")]
        verbose_name = _("workbook balance line")
        verbose_name_plural = _("workbook balance lines")

    def __str__(self):
        return f"{self.month:%m.%Y} {self.code}: {self.end}"


class BalanceClose(models.Model):
    """A closed month: its balance sheet as it stood when closed (USD by line), so the figures don't move when a
    document of the month is changed afterwards. The next month opens with them. Reopened, it is deleted."""

    month = models.DateField(_("month"), unique=True)
    figures = models.JSONField(_("figures"), default=dict)  # {code: amount as text}
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name="+", verbose_name=_("closed by")
    )
    closed_at = models.DateTimeField(_("closed"), auto_now_add=True)

    class Meta:
        ordering = ["-month"]
        verbose_name = _("closed balance sheet")
        verbose_name_plural = _("closed balance sheets")

    def __str__(self):
        return f"{self.month:%m.%Y}"


class FixedAssetLine(models.Model):
    """One fixed asset of a month, from the workbook's «ОС» register (USD): what it was worth at the start, came in,
    went out and wore off. The balance sheet's lines 100–120 add them up (reporting.balance_sheet)."""

    month = models.DateField(_("month"))
    position = models.PositiveSmallIntegerField(_("position"), default=0)
    name = models.CharField(_("name"), max_length=255)
    unit = models.CharField(_("unit"), max_length=20, blank=True)
    opening_quantity = models.DecimalField(_("at the start, quantity"), max_digits=18, decimal_places=4, default=0)
    opening_price = models.DecimalField(_("at the start, price"), max_digits=18, decimal_places=6, default=0)
    opening = models.DecimalField(_("at the start, USD"), max_digits=18, decimal_places=2, default=0)
    added_quantity = models.DecimalField(_("came in, quantity"), max_digits=18, decimal_places=4, default=0)
    added_price = models.DecimalField(_("came in, price"), max_digits=18, decimal_places=6, default=0)
    added = models.DecimalField(_("came in, USD"), max_digits=18, decimal_places=2, default=0)
    disposed_quantity = models.DecimalField(_("went out, quantity"), max_digits=18, decimal_places=4, default=0)
    disposed = models.DecimalField(_("went out, USD"), max_digits=18, decimal_places=2, default=0)
    depreciation = models.DecimalField(_("depreciation, USD"), max_digits=18, decimal_places=2, default=0)
    sheet_depreciation = models.DecimalField(
        _("depreciation in the sheet, USD"), max_digits=18, decimal_places=2, default=0,
        help_text=_("As the «ОС» sheet has it; the system's own when the asset has a useful life."),
    )  # fmt: skip
    cost = models.DecimalField(
        _("initial cost, USD"), max_digits=18, decimal_places=2, null=True, blank=True,
        help_text=_("What it cost when it came in: straight-line depreciation is this ÷ the useful life. Empty: its "
                    "value at the start of the month plus what came in."),
    )  # fmt: skip
    useful_life = models.PositiveSmallIntegerField(
        _("useful life, months"), null=True, blank=True,
        help_text=_("Each asset its own: a car 24, a refrigerator 60… Empty: the sheet's depreciation."),
    )  # fmt: skip
    paid_from = models.ForeignKey(
        "settlements.DtKtRow", models.SET_NULL, null=True, blank=True, related_name="fixed_assets",
        verbose_name=_("paid from («Дт-Кт»)"),
        help_text=_("The «Дт-Кт» row it was paid to: what came in this month is credited to it as received."),
    )  # fmt: skip

    class Meta:
        ordering = ["month", "position"]
        verbose_name = _("fixed asset of the month")
        verbose_name_plural = _("fixed assets of the month")

    def __str__(self):
        return f"{self.month:%m.%Y} {self.name}"

    # As the «ОС» sheet works them out (its columns M, P, Q, R), with one formula for every row: the sheet divides the
    # depreciation by 2 in some rows whatever the quantity, which is how its R total ends off H + K − O.
    @property
    def average_price(self):
        """M: what one unit stands at — (start + came in) ÷ their quantity; a disposal goes out at it."""
        quantity = self.opening_quantity + self.added_quantity
        return (self.opening + self.added) / quantity if quantity else 0

    @property
    def closing_quantity(self):
        """P = F + I − L."""
        return self.opening_quantity + self.added_quantity - self.disposed_quantity

    @property
    def closing_price(self):
        """Q = M − O ÷ P."""
        quantity = self.closing_quantity
        return self.closing / quantity if quantity else 0

    @property
    def monthly_charge(self):
        """Straight-line: the initial cost ÷ the useful life, never more than what is left of it."""
        if not self.useful_life:
            return None
        base = self.cost if self.cost is not None else self.opening + self.added
        left = self.opening + self.added - self.disposed
        return max(min(base / self.useful_life, left), 0)

    def work_out_depreciation(self):
        """The month's depreciation: by the useful life when it has one, else as the sheet has it."""
        from decimal import ROUND_HALF_UP, Decimal

        charge = self.monthly_charge
        self.depreciation = (
            self.sheet_depreciation if charge is None else Decimal(charge).quantize(Decimal("0.01"), ROUND_HALF_UP)
        )

    @property
    def closing(self):
        """R = P × Q = start + came in − went out − depreciation."""
        return self.opening + self.added - self.disposed - self.depreciation


class DailyReport(models.Model):
    """The balance sheet at a day's end and the month's P&L up to it, worked out automatically through the day
    (reporting/daily.py, with the daily reports' timer): the day-by-day history the two pages show."""

    day = models.DateField(_("day"), unique=True)
    balance = models.JSONField(_("balance sheet"), default=dict)  # {code: amount as text}
    pnl = models.JSONField(_("P&L"), default=dict)  # {code: amount as text}, the month up to the day
    # The largest debtors and creditors of «Дт-Кт» at the day's end (balance_sheet.parties), for the home page.
    parties = models.JSONField(_("largest debtors and creditors"), default=dict)
    built_at = models.DateTimeField(_("built"), auto_now=True)

    class Meta:
        ordering = ["-day"]
        verbose_name = _("daily report")
        verbose_name_plural = _("daily reports")

    def __str__(self):
        return f"{self.day:%d.%m.%Y}"


class ComparisonFigure(models.Model):
    """A month of the workbook's «Срав.таб» from before the system kept it: one row's figure and its second column
    (per unit, a share, the liabilities' side). The comparative report shows these for the months the system
    doesn't have in full (reporting/comparison.py)."""

    month = models.DateField(_("month"))
    section = models.CharField(_("section"), max_length=30)
    label = models.CharField(_("name"), max_length=255)  # "" for the section's own total
    position = models.PositiveIntegerField(_("position"), default=0)
    value = models.DecimalField(_("value"), max_digits=18, decimal_places=4, null=True, blank=True)
    second = models.DecimalField(_("second column"), max_digits=18, decimal_places=6, null=True, blank=True)

    class Meta:
        ordering = ["month", "position"]
        constraints = [
            models.UniqueConstraint(fields=["month", "section", "label"], name="comparison_figure_unique"),
        ]
        verbose_name = _("comparative report figure")
        verbose_name_plural = _("comparative report figures")

    def __str__(self):
        return f"{self.month:%m.%Y} {self.section} {self.label}"


class SummarySnapshot(models.Model):
    """A system month of «Свод» as last worked out (summary.py): its figures and the pages behind them, so the page
    opens at once. A closed month's is kept for good; an open month's is worked out again when an hour old, by the
    daily reports' timer or on «Обновить»."""

    month = models.DateField(_("month"), unique=True)
    values = models.JSONField(_("figures"), default=dict)  # {key: amount as text}
    urls = models.JSONField(_("pages"), default=dict)
    built_at = models.DateTimeField(_("built"), auto_now=True)

    class Meta:
        ordering = ["-month"]
        verbose_name = _("summary snapshot")
        verbose_name_plural = _("summary snapshots")

    def __str__(self):
        return f"{self.month:%m.%Y}"
