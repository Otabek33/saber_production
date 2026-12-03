import re
from decimal import Decimal

from django import forms
from django.core.validators import FileExtensionValidator
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from finance_saber.core.forms import BootstrapFormMixin

from .models import (
    ACCOUNT_CURRENCY,
    Account,
    Article,
    ArticleKind,
    Category,
    Company,
    CompanyBankAccount,
    Counterparty,
    DeskKind,
    Kind,
    Operation,
    Region,
    SalesManager,
)

DATE_INPUT = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")


def _not_ahead(day):
    from django.utils import timezone

    if day and day > timezone.localdate():
        raise forms.ValidationError(_("A change takes effect today at the latest."))
    return day


# The whole finance workbook may be uploaded (Situation.xlsx is ~1.2 MB); a daily bank
# statement is a few hundred KB. nginx allows 25 MB (deploy/nginx/finance_saber.conf).
MAX_WORKBOOK_SIZE = 20 * 1024 * 1024


class MoneyField(forms.DecimalField):
    """A decimal field that accepts amounts as people type them.

    "1 850 000", "1,850,000.00", "1850000,50" and "1.850.000,50" are all read
    correctly: spaces are ignored, and when both "," and "." appear the last one
    is the decimal separator. A lone "," followed by one or two digits is a
    decimal comma; otherwise it is a thousands separator.
    """

    widget = forms.TextInput  # number inputs reject spaces and commas

    def __init__(self, **kwargs):
        kwargs.setdefault("max_digits", 18)
        kwargs.setdefault("decimal_places", 2)
        kwargs.setdefault("min_value", Decimal("0.01"))
        super().__init__(**kwargs)

    def widget_attrs(self, widget):
        attrs = super().widget_attrs(widget)
        attrs.pop("step", None)
        attrs.update({"inputmode": "decimal", "autocomplete": "off"})
        return attrs

    def to_python(self, value):
        if isinstance(value, str):
            value = re.sub(r"[\s  ']", "", value)
            if "," in value and "." in value:
                decimal_sep = "," if value.rfind(",") > value.rfind(".") else "."
                thousands_sep = "." if decimal_sep == "," else ","
                value = value.replace(thousands_sep, "").replace(decimal_sep, ".")
            elif value.count(",") == 1 and re.search(r",\d{1,2}$", value):
                value = value.replace(",", ".")
            else:
                value = value.replace(",", "")
        return super().to_python(value)


class OperationForm(BootstrapFormMixin, forms.ModelForm):
    amount = MoneyField(label=_("Amount"))
    to_amount = MoneyField(label=_("Amount received"), required=False)
    rate = MoneyField(label=_("Rate"), required=False, help_text=_("UZS per 1 USD."))

    class Meta:
        model = Operation
        fields = [
            "kind",
            "date",
            "category",
            "account",
            "amount",
            "to_account",
            "to_amount",
            "rate",
            "counterparty",
            "partner",
            "document_number",
            "note",
        ]
        widgets = {
            "kind": forms.RadioSelect,
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "note": forms.TextInput(attrs={"autocomplete": "off"}),
        }

    def __init__(self, *args, desk, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.desk = desk
        categories = Category.objects.for_desk(desk).filter(is_active=True, article__is_active=True)
        if self.instance.category_id:
            # Keep an operation's current category selectable even if it has since been deactivated.
            categories = categories | Category.objects.filter(pk=self.instance.category_id)
        self.fields["category"].queryset = categories.select_related("article")
        # Only this desk's accounts, and no transfers on a single-account desk. No blank
        # option for the type and account: one of them is always chosen.
        kinds = Kind.choices if desk.allows_transfers else [c for c in Kind.choices if c[0] != Kind.TRANSFER]
        self.fields["kind"].choices = kinds
        self.fields["account"].choices = desk.account_choices
        self.fields["to_account"].choices = [("", "—"), *desk.account_choices]
        self.show_account = len(desk.accounts) > 1
        # The rate only matters where foreign currency is kept.
        self.show_rate = any(ACCOUNT_CURRENCY[account] != "UZS" for account in desk.accounts)
        if desk.is_bank:
            self.fields["counterparty"].queryset = Counterparty.objects.select_related("article")
            self.fields["category"].label = _("Article")  # bank lines are classified by article
            del self.fields["partner"]  # the bank's partner is its counterparty's company
        else:
            del self.fields["counterparty"], self.fields["document_number"]
            # Whose money it is: counted in that company's settlement (Settlements).
            self.fields["partner"].queryset = Company.objects.filter(is_own=False).order_by("name")
            self.fields["partner"].widget.attrs["data-searchable"] = ""

    def category_groups(self):
        """Active categories grouped by article, for the <select> with <optgroup>s and type filtering."""
        groups = {}
        for category in self.fields["category"].queryset.order_by(*Category._meta.ordering):
            groups.setdefault(category.article, []).append(category)
        return groups.items()


class CounterpartyForm(BootstrapFormMixin, forms.ModelForm):
    apply_to_existing = forms.BooleanField(
        label=_("Also re-file this counterparty's existing bank lines"),
        required=False,
        initial=True,
    )
    region_from = forms.DateField(
        label=_("In this region from"), required=False, widget=DATE_INPUT,
        help_text=_("When the region changes: from which day. What it paid before stays with its old region. "
                    "Empty: today."),
    )  # fmt: skip

    def clean_region_from(self):
        return _not_ahead(self.cleaned_data.get("region_from"))

    def save(self, commit=True):
        self.instance.history_from = self.cleaned_data.get("region_from")  # read by Counterparty.save
        return super().save(commit=commit)

    class Meta:
        model = Counterparty
        fields = ["reference", "name", "inn", "account_number", "article", "category", "region", "company"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Articles usable on a bank desk (or on every desk), excluding transfers.
        self.fields["article"].queryset = (
            Article.objects.filter(is_active=True)
            .exclude(kind=ArticleKind.TRANSFER)
            .filter(Q(desks__kind=DeskKind.BANK) | Q(desks__isnull=True))
            .distinct()
        )
        self.fields["region"].queryset = Region.objects.filter(is_active=True)
        self.fields["company"].queryset = Company.objects.all()
        if self.instance.pk:
            # The reference identifies the counterparty in statements; changing it would break matching.
            self.fields["reference"].disabled = True

    def clean(self):
        cleaned = super().clean()
        if not self.instance.pk and cleaned.get("reference") and not cleaned.get("name"):
            cleaned["name"] = Counterparty.parse_reference(cleaned["reference"])["name"]
        return cleaned


class CompanyChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, company):
        return f"{company.name} · {company.inn}" if company.inn else company.name


# The company form's fields, in the groups its page shows (cashbook/company_form.html).
COMPANY_SECTIONS = [
    (_("Company"), ["name", "short_name", "inn", "parent", "region", "is_own"]),
    (
        _("Address"),
        ["country", "area", "city", "district", "address", "postal_address", "landmark", "postal_code", "gps"],
    ),
    (_("Contacts and classification"), ["phone", "email", "group", "category", "kind", "work_zones"]),
    (_("Codes"), ["report_code", "smartup_id", "smartup_owner_id", "code", "barcode", "oked", "vat_number"]),
]


class CompanyForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Company
        fields = [name for _title, names in COMPANY_SECTIONS for name in names]
        field_classes = {"parent": CompanyChoiceField}
        widgets = {"parent": forms.Select(attrs={"data-searchable": ""})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Active regions, plus the company's own if it was since deactivated.
        self.fields["region"].queryset = Region.objects.filter(Q(is_active=True) | Q(pk=self.instance.region_id))
        # Any company but this one and its filials (a company can't be under its own filial).
        self.fields["parent"].queryset = Company.objects.exclude(pk__in=self.instance.descendant_ids()).order_by("name")

    def sections(self):
        return [(title, [self[name] for name in names]) for title, names in COMPANY_SECTIONS]


class CompanyBankAccountForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = CompanyBankAccount
        fields = ["mfo", "account_number", "bank", "currency"]


CompanyBankAccountFormSet = forms.inlineformset_factory(
    Company, CompanyBankAccount, form=CompanyBankAccountForm, extra=1, can_delete=True
)


class RegionForm(BootstrapFormMixin, forms.ModelForm):
    """A region and who is in charge of it, picked from the managers (or a new one), from a day on: the weeks before
    keep their manager (RegionManager's history)."""

    manager = forms.ChoiceField(label=_("Sales manager"), required=False)
    new_manager = forms.CharField(label=_("Or a new manager"), required=False, max_length=100,
                                  help_text=_("e.g. TDM6: added to the managers."))  # fmt: skip
    manager_from = forms.DateField(
        label=_("In charge from"), required=False, widget=DATE_INPUT,
        help_text=_("When the manager changes: from which day. The weeks before keep the manager they had. "
                    "Empty: today."),
    )  # fmt: skip

    class Meta:
        model = Region
        fields = ["name", "manager", "is_active", "closing_from", "closed_on"]
        widgets = {"closing_from": DATE_INPUT, "closed_on": DATE_INPUT}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        names = list(SalesManager.objects.filter(is_active=True).values_list("name", flat=True))
        if self.instance.manager and self.instance.manager not in names:
            names.append(self.instance.manager)
        self.fields["manager"].choices = [("", "—"), *((name, name) for name in sorted(names))]
        self.order_fields(["name", "manager", "new_manager", "manager_from", "closing_from", "closed_on", "is_active"])

    def clean_manager_from(self):
        return _not_ahead(self.cleaned_data.get("manager_from"))

    def clean(self):
        cleaned = super().clean()
        closing, closed = cleaned.get("closing_from"), cleaned.get("closed_on")
        if closing and closed and closed < closing:
            self.add_error("closed_on", _("It closes after it starts closing."))
        if (cleaned.get("new_manager") or "").strip():
            cleaned["manager"] = cleaned["new_manager"].strip()
        return cleaned

    def save(self, commit=True):
        self.instance.manager = self.cleaned_data.get("manager") or ""
        self.instance.history_from = self.cleaned_data.get("manager_from")  # read by Region.save
        return super().save(commit=commit)


class StatementUploadForm(BootstrapFormMixin, forms.Form):
    file = forms.FileField(
        label=_("Bank statement (.xlsx, or the bank's .xls of all accounts)"),
        validators=[FileExtensionValidator(["xlsx", "xls"])],
        widget=forms.ClearableFileInput(attrs={"accept": ".xlsx,.xls"}),
    )

    def clean_file(self):
        file = self.cleaned_data["file"]
        if file.size > MAX_WORKBOOK_SIZE:
            raise forms.ValidationError(_("The file is too large (over 20 MB)."))
        return file


class WorkbookUploadForm(BootstrapFormMixin, forms.Form):
    """The finance workbook (Situation.xlsx), checked before it is imported into every cash desk."""

    file = forms.FileField(
        label=_("Finance workbook (.xlsx)"),
        validators=[FileExtensionValidator(["xlsx"])],
        widget=forms.ClearableFileInput(attrs={"accept": ".xlsx"}),
    )

    def clean_file(self):
        file = self.cleaned_data["file"]
        if file.size > MAX_WORKBOOK_SIZE:
            raise forms.ValidationError(_("The file is too large (over 20 MB)."))
        return file


class WorkbookImportForm(forms.Form):
    """The second step: import the checked workbook, deciding about counterparties not in the app yet."""

    ADD, SKIP = "add", "skip"
    counterparties = forms.ChoiceField(
        label=_("New counterparties"),
        choices=[
            (ADD, _("Add them automatically. Their lines go to “Не распределено” until you give them an article.")),
            (SKIP, _("Don't add them: I will create them myself first. Their lines are imported on the next upload.")),
        ],
        widget=forms.RadioSelect,
        initial=ADD,
        required=False,  # only asked when the workbook has new counterparties
    )
    update_changed = forms.BooleanField(
        label=_("Update these rows from Excel: Excel is the official record."),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
        required=False,  # only asked when rows imported before changed in Excel
    )

    def __init__(self, *args, can_add_counterparties=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.can_add_counterparties = can_add_counterparties
        if not can_add_counterparties:
            self.fields["counterparties"].choices = self.fields["counterparties"].choices[1:]
            self.fields["counterparties"].initial = self.SKIP

    @property
    def add_counterparties(self) -> bool:
        return self.can_add_counterparties and self.cleaned_data.get("counterparties") != self.SKIP


class ArticleForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Article
        fields = ["name", "kind", "desks", "position", "in_cash_flow", "is_active"]
        widgets = {"desks": forms.CheckboxSelectMultiple}


class CategoryForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Category
        fields = ["article", "name", "report_line", "is_active"]
        widgets = {"report_line": forms.Select(attrs={"data-searchable": ""})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["report_line"].queryset = self.fields["report_line"].queryset.filter(is_active=True)
        self.fields["report_line"].empty_label = _("Not linked yet")


class LedgerFilterForm(BootstrapFormMixin, forms.Form):
    date_from = forms.DateField(label=_("From"), widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    date_to = forms.DateField(label=_("To"), widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"))
    kind = forms.ChoiceField(label=_("Type"), choices=[("", _("All types")), *Kind.choices], required=False)
    article = forms.ModelChoiceField(
        label=_("Article"), queryset=Article.objects.all(), required=False, empty_label=_("All articles")
    )
    account = forms.ChoiceField(label=_("Account"), choices=[("", _("All accounts")), *Account.choices], required=False)
    q = forms.CharField(label=_("Search"), required=False, widget=forms.TextInput(attrs={"type": "search"}))

    region = forms.ModelChoiceField(
        label=_("Region"), queryset=Region.objects.all(), required=False, empty_label=_("All regions")
    )

    def __init__(self, *args, desk, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["article"].queryset = Article.objects.for_desk(desk)
        if not desk.is_bank:
            del self.fields["region"]
        self.fields["account"].choices = [("", _("All accounts")), *desk.account_choices]
        if not desk.allows_transfers:
            self.fields["kind"].choices = [c for c in self.fields["kind"].choices if c[0] != Kind.TRANSFER]
        self.show_account = len(desk.accounts) > 1

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("date_from") and cleaned.get("date_to") and cleaned["date_from"] > cleaned["date_to"]:
            raise forms.ValidationError(_("The start date is after the end date."))
        return cleaned


class HandbookUploadForm(BootstrapFormMixin, forms.Form):
    """A handbook workbook (from the Download Excel buttons or export_handbooks) to load."""

    file = forms.FileField(
        label=_("Handbook workbook (.xlsx)"),
        validators=[FileExtensionValidator(["xlsx"])],
        widget=forms.ClearableFileInput(attrs={"accept": ".xlsx"}),
    )
    dry_run = forms.BooleanField(label=_("Only check, don't save"), required=False, initial=True)

    def clean_file(self):
        file = self.cleaned_data["file"]
        if file.size > MAX_WORKBOOK_SIZE:
            raise forms.ValidationError(_("The file is too large (over 20 MB)."))
        return file
