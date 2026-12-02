"""Settlements with partners (взаиморасчёты): what each company owes us, or we owe it.

Nothing here is a balance kept up to date: a partner's balance is worked out from
the documents and the money (ledger.py). The only thing stored is where counting
starts: a partner's opening balance on a date, taken from the books kept before.
"""

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

MONEY = {"max_digits": 18, "decimal_places": 2}


class OpeningBalance(models.Model):
    """A partner's balance at the start of ``date``: positive, it owes us; negative, we owe it.

    Documents and payments before that day are not counted for this partner (they are
    in this figure). A partner is a head company; its filials count with it.
    """

    company = models.OneToOneField(
        "cashbook.Company", models.CASCADE, related_name="opening_balance", verbose_name=_("partner")
    )
    date = models.DateField(_("date"), help_text=_("The balance at the start of this day."))
    amount = models.DecimalField(
        _("opening balance"), **MONEY, help_text=_("Positive: the partner owes us. Negative: we owe the partner.")
    )
    note = models.CharField(_("note"), max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name="+", verbose_name=_("created by")
    )
    updated_at = models.DateTimeField(_("updated"), auto_now=True)

    class Meta:
        ordering = ["company__name"]
        verbose_name = _("opening balance")
        verbose_name_plural = _("opening balances")
        permissions = [
            ("import_settlements", _("Can load «Дт-Кт» and openings from the workbook")),
            ("export_settlements", _("Can download settlements to Excel")),
        ]

    def __str__(self):
        return f"{self.company}: {self.amount} ({self.date:%d.%m.%Y})"


# --- «Дт-Кт»: each firm's debit and credit for a month, in USD, as the old workbook's sheets -------------


class Section(models.TextChoices):
    """The parts of the workbook's «ДтКт-Сырье» and «Дт-Кт Внутр.Гр.» sheets, in their order."""

    IMPORT = "import", _("Raw material suppliers: import")
    LOCAL = "local", _("Raw material suppliers: local")
    GROUP = "group", _("Within the group")
    OTHER = "other", _("Other items")


SUPPLIER_SECTIONS = {Section.IMPORT, Section.LOCAL}  # debit is a prepayment, credit a debt


class DtKtRow(models.Model):
    """One line of «Дт-Кт»: a firm (or an item such as НДС, зарплата) whose balance is followed month by month.

    Its money comes by itself from the cash desks and the bank: the «Оборот» row of its company code or
    of its report line. Shipments, receipts, services, VAT, other items and the exchange difference are
    the month's entries (DtKtEntry). Counting starts at ``opening_month`` with ``opening``.
    """

    section = models.CharField(_("section"), max_length=10, choices=Section.choices)
    position = models.PositiveIntegerField(_("position"), default=0)
    name = models.CharField(_("name"), max_length=255)
    short_name = models.CharField(
        _("short name"), max_length=100, blank=True, help_text=_("As the workbook calls it: «OU7», «Хавас».")
    )
    company_code = models.DecimalField(
        _("company code"),
        max_digits=6,
        decimal_places=1,
        null=True,
        blank=True,
        help_text=_("Its money is the «Оборот» row of this code: the companies with it (Справочники › Компании)."),
    )
    line = models.ForeignKey(
        "reporting.ReportLine",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("report line"),
        help_text=_("Or its money is the «Оборот» row of this report line: НДС, зарплата, ОС…"),
    )
    # A row whose money is a report line (an import supplier paid abroad: «Казалпак», «DOHLER») still has a firm:
    # its material receipts and shipments are the row's warehouse. A row with a company code needs none.
    company = models.ForeignKey(
        "cashbook.Company", models.SET_NULL, null=True, blank=True, related_name="dtkt_rows",
        verbose_name=_("firm for the warehouse"),
        help_text=_("Its receipts and shipments are the row's warehouse, when its money is a report line."),
    )  # fmt: skip
    expense_line = models.ForeignKey(
        "reporting.ReportLine", models.SET_NULL, null=True, blank=True, related_name="+",
        verbose_name=_("charged to (P&L)"),
        help_text=_("Its month's credit is this expense or tax in the P&L: salaries, SmartUp, rent, excise, a "
                    "distributor's promotions… Empty: not an expense (its credits are listed on the P&L to check)."),
    )  # fmt: skip

    class ExpenseFrom(models.TextChoices):
        SERVICES = "services", _("«Услуги» only")
        ALL = "all", _("«Услуги» and «Прочие»")
        NONE = "none", _("Not an expense: a settlement (goods bought, a fixed asset, a loan)")

    expense_from = models.CharField(
        _("which credit is the charge"), max_length=10, choices=ExpenseFrom.choices, default=ExpenseFrom.ALL,
        help_text=_("A distributor's «Прочие» are often not a charge (goods, offsets): then «Услуги» only."),
    )  # fmt: skip
    opening_month = models.DateField(_("counted from"), null=True, blank=True)
    opening = models.DecimalField(
        _("opening balance, USD"),
        **MONEY,
        default=0,
        help_text=_("At the start of that month. Positive: debit (it owes us, a prepayment); negative: credit."),
    )
    # The VAT offset account («НДС» in «Прочие»): the other side of every firm's VAT. Its VAT debit is the month's
    # VAT offset of all the other rows (material receipts' VAT included), its credit their VAT debits; only VAT
    # no firm row carries (expenses, sales) is typed in.
    collects_vat = models.BooleanField(
        _("VAT offset account"), default=False,
        help_text=_("Its VAT is the sum of every other firm's VAT offset for the month, counted by itself."),
    )  # fmt: skip
    # The customs («УГТК+СТК» in «Прочие»): the ГТД of imports owed to it, by itself — their fee, duty and excise as
    # its warehouse credit and their VAT as its VAT offset, as the workbook takes them from «Импорт».
    collects_customs = models.BooleanField(
        _("customs account"), default=False,
        help_text=_("The imports' ГТД (fee, duty, excise, VAT) not owed to a firm of their own are its credit."),
    )  # fmt: skip
    # The excise («Акциз» in «Прочие»): the month's excise on sales (excise.py) as its «Прочие» credit, by itself.
    collects_excise = models.BooleanField(
        _("excise account"), default=False,
        help_text=_("Its «Прочие» credit is the month's excise on sales, worked out from «Продажа» and the excise "
                    "rates (Handbooks › Excise)."),
    )  # fmt: skip
    is_active = models.BooleanField(_("active"), default=True)

    class Meta:
        ordering = ["position", "pk"]
        verbose_name = _("Дт-Кт row")
        verbose_name_plural = _("Дт-Кт rows")

    def __str__(self):
        return self.name

    @property
    def source(self) -> str:
        """The «Оборот» row its money comes from (turnover.Row.slug), or ""."""
        if self.company_code is not None:
            return f"company:{self.company_code}"
        return f"line:{self.line_id}" if self.line_id else ""


class EntryKind(models.TextChoices):
    WAREHOUSE = "warehouse", _("Warehouse")
    SERVICES = "services", _("Services")
    VAT = "vat", _("VAT offset")
    OTHER = "other", _("Other items")
    FX = "fx", _("Exchange difference")


class DtKtEntry(models.Model):
    """What a row has besides money in a month, in USD: debit (it owes us more) and credit (less).

    Warehouse: our shipments to it are debit, its returns and what it supplied us credit; a month with no
    warehouse entry takes them from the shipments and material receipts in the system.
    """

    row = models.ForeignKey(DtKtRow, models.CASCADE, related_name="entries", verbose_name=_("row"))
    month = models.DateField(_("month"))
    kind = models.CharField(_("kind"), max_length=10, choices=EntryKind.choices)
    debit = models.DecimalField(_("debit"), **MONEY, default=0)
    credit = models.DecimalField(_("credit"), **MONEY, default=0)
    note = models.CharField(_("note"), max_length=255, blank=True)
    from_workbook = models.BooleanField(
        _("from the workbook"), default=False, editable=False,
        help_text=_("Loaded from «БАЛАНС». A warehouse figure loaded so gives way to the system's own shipments and "
                    "receipts when the row has any that month; it stays beside them as a check."),
    )  # fmt: skip
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name="+", verbose_name=_("created by")
    )
    updated_at = models.DateTimeField(_("updated"), auto_now=True)

    class Meta:
        ordering = ["month", "row", "kind"]
        constraints = [models.UniqueConstraint(fields=["row", "month", "kind"], name="dtkt_entry_once")]
        verbose_name = _("Дт-Кт entry")
        verbose_name_plural = _("Дт-Кт entries")

    def __str__(self):
        return f"{self.row} {self.month:%m.%Y} {self.kind}"


VAT_RATE = 12  # %, on compensations


class Compensation(models.Model):
    """What we owe a distributor for a month (компенсация дистрибьютору), in UZS, as the «Компенсация» workbook.

    1. Salaries: its sales agents' pay (the agents' lines) less its own share of it, ``share`` % of its sales.
    2. OMD: our part of the «трейд акция по OMD» discounts given at its points.
    3. Promotions: the discounts of our promotions at its points.
    4. Defects: the defective goods it returned.

    Total = 1 + 2 + 3 + 4; with VAT on top. In «Дт-Кт» the distributor's «Услуги» are what 1C has; this is the
    calculation they are checked against.
    """

    month = models.DateField(_("month"))
    company = models.ForeignKey(
        "cashbook.Company", models.PROTECT, null=True, blank=True, related_name="compensations",
        verbose_name=_("distributor"),
    )  # fmt: skip
    name = models.CharField(_("name in the file"), max_length=255, blank=True)
    region = models.CharField(
        _("region"), max_length=100, help_text=_("Its «Организация» in SmartUp, e.g. «Bukhara BKH».")
    )
    share = models.DecimalField(
        _("its share, %"), max_digits=6, decimal_places=2, default=0,
        help_text=_("Of its sales: the part of the agents' pay it bears itself."),
    )  # fmt: skip
    omd = models.DecimalField(_("OMD"), **MONEY, default=0)
    promotions = models.DecimalField(_("promotions"), **MONEY, default=0)
    defects = models.DecimalField(_("defects"), **MONEY, default=0)
    # Typed in, they replace what the agents' lines add up to (a fixed pay agreed, a distributor without agents).
    salaries_typed = models.DecimalField(
        _("agents' pay, typed in"), **MONEY, null=True, blank=True,
        help_text=_("Empty: the sum of the agents' pay due."),
    )  # fmt: skip
    sales_typed = models.DecimalField(
        _("sales, typed in"), **MONEY, null=True, blank=True, help_text=_("Empty: the sum of the agents' sales.")
    )
    vat_rate = models.DecimalField(_("VAT, %"), max_digits=5, decimal_places=2, default=VAT_RATE)
    note = models.CharField(_("note"), max_length=255, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, models.PROTECT, null=True, blank=True, related_name="+", verbose_name=_("created by")
    )
    updated_at = models.DateTimeField(_("updated"), auto_now=True)

    class Meta:
        ordering = ["month", "region"]
        constraints = [models.UniqueConstraint(fields=["month", "region", "name"], name="compensation_once")]
        verbose_name = _("distributor compensation")
        verbose_name_plural = _("distributor compensations")

    def __str__(self):
        return f"{self.region} {self.month:%m.%Y}"

    def _agents(self):
        cached = getattr(self, "_prefetched_objects_cache", {}).get("agents")
        return list(cached) if cached is not None else list(self.agents.all())

    @property
    def agents_sales(self) -> Decimal:
        return sum((agent.sales for agent in self._agents()), Decimal(0))

    @property
    def agents_salaries(self) -> Decimal:
        return sum((agent.salary for agent in self._agents()), Decimal(0))

    @property
    def sales(self) -> Decimal:
        return self.sales_typed if self.sales_typed is not None else self.agents_sales

    @property
    def salaries(self) -> Decimal:
        return self.salaries_typed if self.salaries_typed is not None else self.agents_salaries

    @property
    def own_part(self) -> Decimal:
        """What it bears itself: its share of its sales."""
        return self.sales * self.share / 100

    @property
    def salary_part(self) -> Decimal:
        return self.salaries - self.own_part

    @property
    def total(self):
        return self.salary_part + self.omd + self.promotions + self.defects

    @property
    def vat(self):
        return self.total * self.vat_rate / 100

    @property
    def with_vat(self):
        return self.total + self.vat


class CompensationAgent(models.Model):
    """A sales agent of the distributor in the month: the pay due («Кулга олиш») and the sales made."""

    compensation = models.ForeignKey(Compensation, models.CASCADE, related_name="agents")
    zone = models.CharField(_("work zone"), max_length=100, help_text=_("e.g. «BKH CR11»."))
    name = models.CharField(_("agent"), max_length=255, blank=True)
    salary = models.DecimalField(_("pay due"), **MONEY, default=0)
    sales = models.DecimalField(_("sales"), **MONEY, default=0)

    class Meta:
        ordering = ["zone"]
        verbose_name = _("sales agent")
        verbose_name_plural = _("sales agents")

    def __str__(self):
        return f"{self.zone} {self.name}"
