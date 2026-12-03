"""Cash desk ledger: the "Касса" sheets of the finance workbook as data.

A CashDesk (e.g. "Касса БОН") holds three accounts: UZS cash, USD cash and a
UZS card. Every movement of money is one Operation:

* income   — money comes into an account   (Приход)
* expense  — money leaves an account       (Расход)
* transfer — money moves between accounts  (Перевод), including currency
             exchange, where the amount received differs from the amount sent.

Operations are classified by the handbook: a Category ("ЗП") belongs to a
cash-flow Article ("Взаиморасчеты с персоналом"), and the article fixes which
kind of operation may use it. Operations are never deleted; cancelling one keeps
it for the audit trail and removes it from the balances.
"""

import datetime
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

MONEY = {"max_digits": 18, "decimal_places": 2}
POSITIVE = [MinValueValidator(Decimal("0.01"))]


class Kind(models.TextChoices):
    # Contexts keep these apart from the same words elsewhere (e.g. "Расходы" on the dashboard).
    INCOME = "income", pgettext_lazy("operation type", "Income")
    EXPENSE = "expense", pgettext_lazy("operation type", "Expense")
    TRANSFER = "transfer", pgettext_lazy("operation type", "Transfer")


class ArticleKind(models.TextChoices):
    """An article's direction: like Kind, plus articles used both ways (e.g. sales and their refunds)."""

    INCOME = Kind.INCOME.value, Kind.INCOME.label
    EXPENSE = Kind.EXPENSE.value, Kind.EXPENSE.label
    TRANSFER = Kind.TRANSFER.value, Kind.TRANSFER.label
    BOTH = "both", _("Income or expense")


class Account(models.TextChoices):
    CASH_UZS = "cash_uzs", _("Cash UZS")
    CASH_USD = "cash_usd", _("Cash USD")
    CARD = "card", _("Card")
    BANK = "bank", _("Bank account")
    # The bank's other accounts, as in «Фин оборот»: UZS put aside for a conversion («Азия блок»), the
    # currency accounts it lands on («Азия USD», «RUBL»), and the export proceeds account («Азия экспорт»).
    # Money moves between them by transfers; import suppliers are paid from the currency accounts.
    BANK_BLOCK = "bank_block", _("Conversion block (UZS)")
    BANK_USD = "bank_usd", _("Currency account USD")
    BANK_EXPORT = "bank_exp", _("Export account USD")
    BANK_RUB = "bank_rub", _("Currency account RUB")


ACCOUNT_CURRENCY = {
    Account.CASH_UZS: "UZS",
    Account.CASH_USD: "USD",
    Account.CARD: "UZS",
    Account.BANK: "UZS",
    Account.BANK_BLOCK: "UZS",
    Account.BANK_USD: "USD",
    Account.BANK_EXPORT: "USD",
    Account.BANK_RUB: "RUB",
}
BANK_SUB_ACCOUNTS = [Account.BANK_BLOCK, Account.BANK_USD, Account.BANK_EXPORT, Account.BANK_RUB]
# How each account appears on the cash desk page: column header, balance icon and colour.
ACCOUNT_DISPLAY = {
    Account.CASH_UZS: {"short": "UZS", "icon": "solar:wallet-money-line-duotone", "color": "primary"},
    Account.CASH_USD: {"short": "USD", "icon": "solar:dollar-minimalistic-line-duotone", "color": "success"},
    Account.CARD: {"short": _("Card"), "icon": "solar:card-line-duotone", "color": "warning"},
    Account.BANK: {"short": "UZS", "icon": "solar:buildings-2-line-duotone", "color": "info"},
    Account.BANK_BLOCK: {
        "short": _("Block"),
        "icon": "solar:lock-keyhole-minimalistic-line-duotone",
        "color": "secondary",
    },
    Account.BANK_USD: {"short": "USD", "icon": "solar:dollar-minimalistic-line-duotone", "color": "success"},
    Account.BANK_EXPORT: {"short": _("Export"), "icon": "solar:global-line-duotone", "color": "primary"},
    Account.BANK_RUB: {"short": "RUB", "icon": "solar:wallet-money-line-duotone", "color": "warning"},
}


class DeskKind(models.TextChoices):
    CASH = "cash", _("Cash")
    BANK = "bank", _("Bank")


def cash_accounts():
    return [Account.CASH_UZS, Account.CASH_USD, Account.CARD]


all_accounts = cash_accounts  # the old name, still referenced by migration 0004


class CashDesk(models.Model):
    name = models.CharField(_("name"), max_length=100, unique=True)
    slug = models.SlugField(_("slug"), max_length=50, unique=True)
    kind = models.CharField(
        _("type"),
        max_length=10,
        choices=DeskKind.choices,
        default=DeskKind.CASH,
        help_text=_("A bank desk records statement lines with counterparties."),
    )
    accounts = models.JSONField(
        _("accounts"),
        default=cash_accounts,
        help_text=_("Which accounts this desk keeps, e.g. only UZS cash."),
    )
    position = models.PositiveSmallIntegerField(_("position"), default=0, help_text=_("Order in lists and reports."))
    # A desk of another organisation (Инкасса & Розница) is kept here but isn't BON's money: off.
    in_fin_turnover = models.BooleanField(
        _("in «Фин оборот»"),
        default=True,
        help_text=_("Off for a desk of another organisation: its money stays out of «Оборот» and the expenses report."),
    )
    is_active = models.BooleanField(_("active"), default=True)

    class Meta:
        ordering = ["position", "name"]
        verbose_name = _("cash desk")
        verbose_name_plural = _("cash desks")

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("cashbook:operations", kwargs={"desk": self.slug})

    def clean(self):
        if not self.accounts or set(self.accounts) - set(Account.values):
            message = _("Choose one or more of: %(accounts)s.") % {"accounts": ", ".join(Account.values)}
            raise ValidationError({"accounts": message})

    @property
    def account_choices(self) -> list[tuple[str, str]]:
        """This desk's accounts as (value, label), in the standard order."""
        return [(value, label) for value, label in Account.choices if value in self.accounts]

    @property
    def allows_transfers(self) -> bool:
        return len(self.accounts) > 1

    @property
    def is_bank(self) -> bool:
        return self.kind == DeskKind.BANK


class ArticleQuerySet(models.QuerySet):
    def for_desk(self, desk):
        """Articles usable on ``desk``: those limited to it, and those not limited to any desk."""
        return self.filter(models.Q(desks=desk) | models.Q(desks__isnull=True)).distinct()


# Bookkeeping articles: they move balances but are not money coming in or going out.
BOOKKEEPING_ARTICLES = ("Начальный остаток", "Корректировка остатка (+)", "Корректировка остатка (−)")


class Article(models.Model):
    """Cash-flow article (статья ДДС), e.g. "Взаиморасчеты с персоналом"."""

    name = models.CharField(_("name"), max_length=100, unique=True)
    kind = models.CharField(_("type"), max_length=10, choices=ArticleKind.choices)
    desks = models.ManyToManyField(
        CashDesk,
        blank=True,
        related_name="articles",
        verbose_name=_("cash desks"),
        help_text=_("Leave empty to use the article on every cash desk."),
    )
    position = models.PositiveSmallIntegerField(_("position"), default=0, help_text=_("Order in lists and reports."))
    in_cash_flow = models.BooleanField(
        _("counts in cash flow"),
        default=True,
        help_text=_("Untick for bookkeeping entries such as opening balances and balance corrections."),
    )
    is_active = models.BooleanField(_("active"), default=True)

    objects = ArticleQuerySet.as_manager()

    class Meta:
        ordering = ["kind", "position", "name"]
        verbose_name = _("article")
        verbose_name_plural = _("articles")

    def __str__(self):
        return self.name

    def is_available_on(self, desk) -> bool:
        desk_ids = {d.pk for d in self.desks.all()}
        return not desk_ids or desk.pk in desk_ids

    def accepts(self, kind: str) -> bool:
        """Whether an operation of ``kind`` (income / expense / transfer) can use this article."""
        if self.kind == ArticleKind.BOTH:
            return kind in (Kind.INCOME, Kind.EXPENSE)
        return self.kind == kind


class CategoryQuerySet(models.QuerySet):
    def for_desk(self, desk):
        """Categories whose article is usable on ``desk``."""
        return self.filter(article__in=Article.objects.for_desk(desk))


class Category(models.Model):
    """Category within an article, e.g. "ЗП" under "Взаиморасчеты с персоналом"."""

    article = models.ForeignKey(Article, models.PROTECT, related_name="categories", verbose_name=_("article"))
    name = models.CharField(_("name"), max_length=100)
    # Where its operations go in the financial reports (reporting.ReportLine). Empty: not yet linked.
    report_line = models.ForeignKey(
        "reporting.ReportLine",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="categories",
        verbose_name=_("report line"),
        help_text=_("Where its operations go in the expenses report and the ОФР."),
    )
    is_active = models.BooleanField(_("active"), default=True)

    objects = CategoryQuerySet.as_manager()

    class Meta:
        ordering = ["article__kind", "article__position", "article__name", "name"]
        verbose_name = _("category")
        verbose_name_plural = _("categories")
        constraints = [
            models.UniqueConstraint(fields=["article", "name"], name="unique_category_per_article"),
        ]

    def __str__(self):
        return f"{self.article.name} › {self.name}"


# History «from the beginning»: what was there before any change was recorded.
HISTORY_START = datetime.date(2000, 1, 1)


class SalesManager(models.Model):
    """A sales manager (TDM2, TDM3…) a region is in the charge of — the handbook regions pick from."""

    name = models.CharField(_("name"), max_length=100, unique=True)
    is_active = models.BooleanField(_("active"), default=True)

    class Meta:
        ordering = ["name"]
        verbose_name = _("sales manager")
        verbose_name_plural = _("sales managers")

    def __str__(self):
        return self.name


class Region(models.Model):
    """Sales region of a counterparty, e.g. "Tash reg", "KEY ACCOUNT", "Samarqand".

    ``manager`` is who is in charge of it now; who was when is RegionManager's dated history, written by ``save``
    (from ``history_from``, set by the form, else today) — so a week gone keeps its manager.
    """

    name = models.CharField(_("name"), max_length=100, unique=True)
    manager = models.CharField(_("sales manager"), max_length=100, blank=True, help_text=_("e.g. TDM2"))
    is_active = models.BooleanField(_("active"), default=True)
    # A region wound down: from ``closing_from`` nothing more is shipped there, only what its firms owe is collected
    # (it stays in the collections until they have paid); from ``closed_on`` it is out of the plan altogether.
    closing_from = models.DateField(
        _("closing from"), null=True, blank=True,
        help_text=_("From this day nothing is shipped there; what its firms owe is still collected."),
    )  # fmt: skip
    closed_on = models.DateField(
        _("closed from"), null=True, blank=True, help_text=_("From this day it is out of the collections plan."),
    )  # fmt: skip

    class Meta:
        ordering = ["name"]
        verbose_name = _("region")
        verbose_name_plural = _("regions")

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        before = type(self).objects.filter(pk=self.pk).values_list("manager", flat=True).first() if self.pk else None
        super().save(*args, **kwargs)
        if (self.manager or "") != (before or ""):
            first = not self.manager_history.exists()
            when = getattr(self, "history_from", None) or (HISTORY_START if first else timezone.localdate())
            manager = SalesManager.objects.get_or_create(name=self.manager.strip())[0] if self.manager.strip() else None
            RegionManager.objects.update_or_create(region=self, valid_from=when, defaults={"manager": manager})

    def status_on(self, day: datetime.date | None = None) -> str:
        """ "open", "closing" (collecting what is owed, nothing shipped) or "closed", on ``day`` (today)."""
        day = day or timezone.localdate()
        if self.closed_on and self.closed_on <= day:
            return "closed"
        if self.closing_from and self.closing_from <= day:
            return "closing"
        return "open"

    @property
    def status(self) -> str:
        return self.status_on()


class RegionManager(models.Model):
    """Who was in charge of a region from a day on (the next row ends it); no manager: nobody."""

    region = models.ForeignKey(Region, models.CASCADE, related_name="manager_history", verbose_name=_("region"))
    manager = models.ForeignKey(SalesManager, models.PROTECT, null=True, blank=True, related_name="regions",
                                verbose_name=_("sales manager"))  # fmt: skip
    valid_from = models.DateField(_("from"))
    created_at = models.DateTimeField(_("created"), auto_now_add=True)

    class Meta:
        ordering = ["region", "valid_from"]
        verbose_name = _("region's manager")
        verbose_name_plural = _("regions' managers")
        constraints = [models.UniqueConstraint(fields=["region", "valid_from"], name="one_manager_per_region_day")]

    def __str__(self):
        return f"{self.region}: {self.manager or '—'} ({self.valid_from:%d.%m.%Y})"


class CompanyQuerySet(models.QuerySet):
    def heads(self):
        """Companies that aren't a filial of another one."""
        return self.filter(parent__isnull=True)


class Company(models.Model):
    """A company, ours or a counterparty, or a filial of one (a shop, a warehouse, a branch).

    A head company is found by its INN, unique among head companies; a filial may repeat
    its head's INN or have none. Companies from SmartUp keep its ID ("ИД") and their
    owner's ("ИД владельца"), so a file loaded again updates them and a filial whose
    owner comes later is attached then. Bank accounts are connected to a company in two
    ways: the requisites it gives (CompanyBankAccount) and the counterparties of bank
    statements (Counterparty.company).
    """

    name = models.CharField(_("name"), max_length=255)
    inn = models.CharField(
        _("INN"), max_length=20, blank=True, help_text=_("Unique among head companies; a filial may repeat its head's.")
    )
    parent = models.ForeignKey(
        "self",
        models.PROTECT,
        null=True,
        blank=True,
        related_name="filials",
        verbose_name=_("head company"),
        help_text=_("Fill in for a filial: a shop, a warehouse or a branch of that company."),
    )
    is_own = models.BooleanField(_("our company"), default=False, help_text=_("One of our own companies."))
    region = models.ForeignKey(
        Region,
        models.PROTECT,
        null=True,
        blank=True,
        related_name="companies",
        verbose_name=_("region"),
        help_text=_("Not required, but please choose one: reports by region count the company there."),
    )
    # As SmartUp's "Юридическое лицо" export gives them.
    smartup_id = models.CharField(_("SmartUp ID"), max_length=20, blank=True)
    smartup_owner_id = models.CharField(
        _("owner's SmartUp ID"), max_length=20, blank=True, help_text=_("The head company's ID in SmartUp.")
    )
    code = models.CharField(_("code"), max_length=50, blank=True)
    barcode = models.CharField(_("barcode"), max_length=50, blank=True)
    short_name = models.CharField(_("alternative name"), max_length=255, blank=True)
    oked = models.CharField(_("OKED"), max_length=20, blank=True, help_text=_("Activity code."))
    vat_number = models.CharField(_("VAT registration code"), max_length=20, blank=True)
    country = models.CharField(_("country"), max_length=100, blank=True)
    area = models.CharField(_("region (address)"), max_length=100, blank=True)
    city = models.CharField(_("city / settlement"), max_length=100, blank=True)
    district = models.CharField(_("street / district"), max_length=255, blank=True)
    address = models.CharField(_("address"), max_length=500, blank=True)
    postal_address = models.CharField(_("postal address"), max_length=500, blank=True)
    landmark = models.CharField(_("landmark"), max_length=255, blank=True)
    postal_code = models.CharField(_("postal code"), max_length=20, blank=True)
    group = models.CharField(_("group"), max_length=100, blank=True)
    category = models.CharField(_("category"), max_length=100, blank=True)
    kind = models.CharField(_("type"), max_length=100, blank=True)
    phone = models.CharField(_("phone"), max_length=100, blank=True)
    email = models.CharField(_("email"), max_length=254, blank=True)
    gps = models.CharField(_("GPS coordinates"), max_length=100, blank=True)
    work_zones = models.CharField(_("work zones"), max_length=255, blank=True)
    # Its code in the old «Фин оборот» workbook (81 HAVAS FOOD, 82.1…): the reports show it, and its
    # rows load onto this company (cashbook/company_codes.py). Several companies may share a group's code.
    report_code = models.DecimalField(
        _("«Фин оборот» code"),
        max_digits=6,
        decimal_places=1,
        null=True,
        blank=True,
        db_index=True,
        help_text=_("The company's code in «Фин оборот», e.g. 82 or 89.1."),
    )
    created_at = models.DateTimeField(_("created"), auto_now_add=True)

    objects = CompanyQuerySet.as_manager()

    class Meta:
        ordering = ["-is_own", "name"]  # ours first
        verbose_name = _("company")
        verbose_name_plural = _("companies")
        constraints = [
            models.UniqueConstraint(
                fields=["inn"],
                condition=models.Q(parent__isnull=True) & ~models.Q(inn=""),
                name="unique_head_inn",
                violation_error_message=_(
                    "A head company with this INN already exists. To add a shop or branch of it, choose it as the "
                    "head company."
                ),
            ),
            models.UniqueConstraint(
                fields=["smartup_id"],
                condition=~models.Q(smartup_id=""),
                name="unique_smartup_id",
                violation_error_message=_("Another company already has this SmartUp ID."),
            ),
            models.CheckConstraint(
                condition=models.Q(parent__isnull=True) | ~models.Q(parent=models.F("pk")),
                name="company_not_own_filial",
            ),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("cashbook:company", args=[self.pk])

    @property
    def fin_code(self) -> Decimal | None:
        """Its «Фин оборот» code, or its head company's for a filial without one."""
        if self.report_code is not None:
            return self.report_code
        return self.parent.report_code if self.parent_id and self.parent else None

    @property
    def is_filial(self) -> bool:
        return self.parent_id is not None

    @property
    def head(self) -> "Company":
        """The top of the company's chain of head companies (itself for a head company)."""
        company, seen = self, {self.pk}
        while company.parent_id and company.parent_id not in seen:
            seen.add(company.parent_id)
            company = company.parent
        return company

    @property
    def map_url(self) -> str:
        """A map link for the GPS coordinates ("lat,lon[,zoom]"), or ""."""
        parts = [part.strip() for part in self.gps.split(",")]
        if len(parts) >= 2 and all(part.replace(".", "", 1).lstrip("-").isdigit() for part in parts[:2]):
            return f"https://maps.google.com/?q={parts[0]},{parts[1]}"
        return ""

    def descendant_ids(self) -> set[int]:
        """This company's pk and those of its filials, theirs, and so on (empty for an unsaved company)."""
        if not self.pk:
            return set()
        found, level = {self.pk}, {self.pk}
        while level:
            level = set(Company.objects.filter(parent__in=level).exclude(pk__in=found).values_list("pk", flat=True))
            found |= level
        return found

    def clean(self):
        super().clean()
        if self.parent_id and self.parent_id in self.descendant_ids():
            raise ValidationError({"parent": _("A company can't be a filial of itself or of its own filial.")})


class CompanyAlias(models.Model):
    """Another name a company goes by in an outside system's file, e.g. a SmartUp report's «Клиент»."""

    name = models.CharField(_("name"), max_length=255, unique=True)
    company = models.ForeignKey(Company, models.CASCADE, related_name="aliases", verbose_name=_("company"))
    source = models.CharField(_("source"), max_length=50, blank=True, help_text=_("e.g. SmartUp"))

    class Meta:
        ordering = ["company", "name"]
        verbose_name = _("company alias")
        verbose_name_plural = _("company aliases")

    def __str__(self):
        return f"{self.name} → {self.company}"


class CompanyBankAccount(models.Model):
    """A bank account the company gives as its requisites (SmartUp: МФО, расчетный счет, банк, валюта)."""

    company = models.ForeignKey(Company, models.CASCADE, related_name="bank_accounts", verbose_name=_("company"))
    mfo = models.CharField(_("MFO"), max_length=10, blank=True, help_text=_("Bank code."))
    account_number = models.CharField(_("account number"), max_length=40)
    bank = models.CharField(_("bank"), max_length=255, blank=True)
    currency = models.CharField(_("currency code"), max_length=3, blank=True, help_text=_("Empty: the base currency."))

    class Meta:
        ordering = ["company", "account_number"]
        verbose_name = _("bank account")
        verbose_name_plural = _("bank accounts")
        constraints = [
            models.UniqueConstraint(fields=["company", "mfo", "account_number"], name="unique_company_bank_account")
        ]

    def __str__(self):
        return f"{self.account_number} ({self.mfo})" if self.mfo else self.account_number


class Counterparty(models.Model):
    """A bank counterparty as the statement names it: "account/INN/name".

    Its article and region classify every bank line with this counterparty, so
    a counterparty is classified once and later statements follow automatically.
    """

    reference = models.CharField(
        _("statement reference"),
        max_length=300,
        unique=True,
        help_text=_('As in the bank statement: "account/INN/name".'),
    )
    account_number = models.CharField(_("account number"), max_length=30, blank=True)
    inn = models.CharField(_("INN"), max_length=20, blank=True)
    name = models.CharField(_("name"), max_length=255)
    article = models.ForeignKey(
        Article,
        models.PROTECT,
        null=True,
        blank=True,
        related_name="counterparties",
        verbose_name=_("article"),
        help_text=_("Used for this counterparty's bank lines."),
    )
    # Finer than the article: the category its lines go to (learned from «Фин оборот»'s codes, or chosen).
    category = models.ForeignKey(
        "Category",
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="counterparties",
        verbose_name=_("category"),
        help_text=_("Its bank lines go here; empty: the article's own category."),
    )
    region = models.ForeignKey(
        Region, models.PROTECT, null=True, blank=True, related_name="counterparties", verbose_name=_("region")
    )
    company = models.ForeignKey(
        Company,
        models.SET_NULL,
        null=True,
        blank=True,
        related_name="accounts",
        verbose_name=_("company"),
        help_text=_("The company this bank account belongs to."),
    )
    created_at = models.DateTimeField(_("created"), auto_now_add=True)

    class Meta:
        ordering = ["name"]
        verbose_name = _("counterparty")
        verbose_name_plural = _("counterparties")

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        """The region it is in now; which it was in when is CounterpartyRegion's dated history, written here from
        ``history_from`` (set by the form), else today — or «from the beginning» for its first region."""
        before = type(self).objects.filter(pk=self.pk).values_list("region_id", flat=True).first() if self.pk else None
        super().save(*args, **kwargs)
        if self.region_id != before:
            first = not self.region_history.exists()
            if first and self.region_id is None:
                return
            when = getattr(self, "history_from", None) or (HISTORY_START if first else timezone.localdate())
            CounterpartyRegion.objects.update_or_create(counterparty=self, valid_from=when,
                                                        defaults={"region_id": self.region_id})  # fmt: skip

    @classmethod
    def parse_reference(cls, reference: str) -> dict:
        """Split "20208000900713230001/304577774/GOODWILL ..." into account number, INN and name."""
        parts = reference.split("/", 2)
        if len(parts) == 3 and parts[0].strip().isdigit():
            return {"account_number": parts[0].strip(), "inn": parts[1].strip(), "name": parts[2].strip() or reference}
        return {"account_number": "", "inn": "", "name": reference}


class CounterpartyRegion(models.Model):
    """The region a counterparty is in from a day on (the next row ends it); no region: in none.

    Collections by region (planning) credit each receipt to the region its payer was in on its day, so moving a
    counterparty doesn't move what it paid before.
    """

    counterparty = models.ForeignKey(Counterparty, models.CASCADE, related_name="region_history",
                                     verbose_name=_("counterparty"))  # fmt: skip
    region = models.ForeignKey(Region, models.PROTECT, null=True, blank=True, related_name="member_history",
                               verbose_name=_("region"))  # fmt: skip
    valid_from = models.DateField(_("from"))
    created_at = models.DateTimeField(_("created"), auto_now_add=True)

    class Meta:
        ordering = ["counterparty", "valid_from"]
        verbose_name = _("counterparty's region")
        verbose_name_plural = _("counterparties' regions")
        constraints = [
            models.UniqueConstraint(fields=["counterparty", "valid_from"], name="one_region_per_counterparty_day")
        ]

    def __str__(self):
        return f"{self.counterparty}: {self.region or '—'} ({self.valid_from:%d.%m.%Y})"


class OperationQuerySet(models.QuerySet):
    def posted(self):
        """Operations that count towards balances (not cancelled)."""
        return self.filter(is_cancelled=False)


class Operation(models.Model):
    desk = models.ForeignKey(CashDesk, models.PROTECT, related_name="operations", verbose_name=_("cash desk"))
    kind = models.CharField(_("type"), max_length=10, choices=Kind.choices)
    date = models.DateField(_("date"), db_index=True)
    category = models.ForeignKey(Category, models.PROTECT, related_name="operations", verbose_name=_("category"))
    account = models.CharField(
        _("account"),
        max_length=10,
        choices=Account.choices,
        help_text=_("For a transfer, the account the money leaves."),
    )
    amount = models.DecimalField(_("amount"), **MONEY, validators=POSITIVE)
    # Transfers only: where the money goes and how much arrives there.
    to_account = models.CharField(_("to account"), max_length=10, choices=Account.choices, blank=True)
    to_amount = models.DecimalField(_("amount received"), **MONEY, validators=POSITIVE, null=True, blank=True)
    rate = models.DecimalField(
        _("exchange rate"),
        max_digits=12,
        decimal_places=2,
        validators=POSITIVE,
        null=True,
        blank=True,
        help_text=_("UZS per 1 USD (on a RUB account: UZS per 1 RUB)."),
    )
    note = models.CharField(_("note"), max_length=500, blank=True)
    # Bank desks: who paid or was paid, and the bank's document number.
    counterparty = models.ForeignKey(
        Counterparty,
        models.PROTECT,
        null=True,
        blank=True,
        related_name="operations",
        verbose_name=_("counterparty"),
    )
    document_number = models.CharField(_("document no."), max_length=50, blank=True)
    partner = models.ForeignKey(
        Company,
        models.PROTECT,
        null=True,
        blank=True,
        related_name="operations",
        verbose_name=_("partner"),
        help_text=_("Whose money it is (cash desks); on the bank, the company of its counterparty."),
    )
    # Where an imported operation came from, e.g. "Situation.xlsx/Касса Бон/2000/1" (file/sheet/row/part).
    # Lets an import be re-run without creating duplicates. Empty for operations entered in the app.
    source = models.CharField(_("source"), max_length=200, blank=True, editable=False)

    is_cancelled = models.BooleanField(_("cancelled"), default=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        models.PROTECT,
        related_name="+",
        verbose_name=_("created by"),
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(_("created"), auto_now_add=True)
    updated_at = models.DateTimeField(_("updated"), auto_now=True)

    objects = OperationQuerySet.as_manager()

    class Meta:
        ordering = ["date", "id"]
        verbose_name = _("operation")
        verbose_name_plural = _("operations")
        # Each a separate action on the Roles page (users/roles.py): cancelling is not editing, loading many
        # operations at once is not typing one, and a download takes the data out.
        permissions = [
            ("cancel_operation", _("Can cancel and restore operations")),
            ("import_operations", _("Can load operations from Excel and bank statements")),
            ("export_operations", _("Can download operations to Excel")),
        ]
        indexes = [models.Index(fields=["desk", "date", "id"])]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="operation_amount_positive"),
            models.UniqueConstraint(
                fields=["desk", "source"],
                condition=~models.Q(source=""),
                name="unique_operation_source_per_desk",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(kind=Kind.TRANSFER, to_amount__gt=0) & ~models.Q(to_account="")
                    | ~models.Q(kind=Kind.TRANSFER) & models.Q(to_account="", to_amount__isnull=True)
                ),
                name="operation_transfer_fields",
            ),
        ]

    def __str__(self):
        return f"{self.date} {self.get_kind_display()} {self.amount} {self.get_account_display()}"

    def clean(self):
        errors = {}
        if self.category_id and self.kind and not self.category.article.accepts(self.kind):
            errors["category"] = _("This category belongs to a %(kind)s article.") % {
                "kind": self.category.article.get_kind_display().lower()
            }
        if self.kind == Kind.TRANSFER:
            if not self.to_account:
                errors["to_account"] = _("Choose the account the money goes to.")
            elif self.to_account == self.account:
                errors["to_account"] = _("Choose a different account from the one the money leaves.")
            elif ACCOUNT_CURRENCY[self.account] == ACCOUNT_CURRENCY[self.to_account]:
                # Same currency: the same amount arrives as leaves.
                if self.to_amount and self.amount and self.to_amount != self.amount:
                    errors["to_amount"] = _("Both accounts are in the same currency, so the amounts must match.")
                else:
                    self.to_amount = self.amount
            elif self.amount and not self.to_amount:
                errors["to_amount"] = _("Enter the amount received in the other currency.")
        else:
            self.to_account = ""
            self.to_amount = None
        if self.desk_id:
            if self.account and self.account not in self.desk.accounts:
                errors.setdefault("account", _("This cash desk doesn't keep this account."))
            if self.to_account and self.to_account not in self.desk.accounts:
                errors.setdefault("to_account", _("This cash desk doesn't keep this account."))
            if self.category_id and not self.category.article.is_available_on(self.desk):
                errors.setdefault("category", _("This category isn't used on this cash desk."))
        if errors:
            raise ValidationError(errors)

    def movements(self):
        """This operation's effect on each account, as {account: signed amount}."""
        if self.kind == Kind.INCOME:
            return {self.account: self.amount}
        if self.kind == Kind.EXPENSE:
            return {self.account: -self.amount}
        return {self.account: -self.amount, self.to_account: self.to_amount}


class ExchangeRate(models.Model):
    """UZS per 1 USD from a date on (the Central Bank rate), used to show USD amounts in UZS."""

    date = models.DateField(_("date"), unique=True)
    rate = models.DecimalField(_("rate"), max_digits=12, decimal_places=2, validators=POSITIVE)

    class Meta:
        ordering = ["-date"]
        get_latest_by = "date"
        verbose_name = _("exchange rate")
        verbose_name_plural = _("exchange rates")

    def __str__(self):
        return f"{self.date:%d.%m.%Y}: {self.rate}"

    @classmethod
    def on(cls, date):
        """The rate in force on ``date`` (the latest one set on or before it), or None."""
        found = cls.objects.filter(date__lte=date).first()
        return found.rate if found else None
