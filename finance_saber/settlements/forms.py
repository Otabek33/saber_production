from decimal import Decimal

from django import forms
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from finance_saber.cashbook.forms import HandbookUploadForm, MoneyField
from finance_saber.cashbook.models import Company
from finance_saber.core.forms import BootstrapFormMixin

from .models import Compensation, DtKtRow, EntryKind, OpeningBalance


class SignedMoneyField(MoneyField):
    """An amount typed as people type it, which may be negative ("-1 250 000")."""

    def __init__(self, **kwargs):
        kwargs.setdefault("min_value", None)
        super().__init__(**kwargs)

    def to_python(self, value):
        if isinstance(value, str) and value.strip().startswith(("-", "−")):
            amount = super().to_python(value.strip().lstrip("-−"))
            return -amount if amount is not None else None
        return super().to_python(value)


class OpeningBalanceForm(BootstrapFormMixin, forms.ModelForm):
    amount = SignedMoneyField(
        label=_("Opening balance"), help_text=_("Positive: the partner owes us. Negative: we owe the partner.")
    )

    class Meta:
        model = OpeningBalance
        fields = ["date", "amount", "note"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}

    def clean_amount(self):
        return self.cleaned_data["amount"] or Decimal(0)


class PeriodForm(forms.Form):
    """The акт сверки's period; both ends may be left open."""

    date_from = forms.DateField(required=False)
    date_to = forms.DateField(required=False)


class MonthField(forms.DateField):
    """A month typed as YYYY-MM (an <input type="month">), kept as its first day."""

    widget = forms.DateInput(attrs={"type": "month"}, format="%Y-%m")
    input_formats = ["%Y-%m", "%Y-%m-%d"]

    def to_python(self, value):
        day = super().to_python(value)
        return day.replace(day=1) if day else day


class DtKtRowForm(BootstrapFormMixin, forms.ModelForm):
    opening_month = MonthField(
        label=_("Counted from"),
        required=False,
        help_text=_("The month its opening balance is for. Empty: from the first month."),
    )
    opening = SignedMoneyField(
        label=_("Opening balance, USD"),
        required=False,
        help_text=_("Positive: debit (it owes us, our prepayment). Negative: credit (we owe it)."),
    )

    class Meta:
        model = DtKtRow
        fields = ["section", "name", "short_name", "company_code", "line", "company", "opening_month", "opening",
                  "position", "expense_line", "expense_from", "collects_vat", "collects_customs", "collects_excise",
                  "is_active"]  # fmt: skip

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from finance_saber.reporting.models import ReportLine, Section

        self.fields["line"].queryset = ReportLine.objects.filter(is_active=True).order_by("position", "code")
        charges = (Section.PRODUCTION, Section.SELLING, Section.ADMIN, Section.OTHER, Section.FINANCIAL, Section.TAX)
        chosen = self.instance.expense_line_id
        self.fields["expense_line"].queryset = ReportLine.objects.filter(
            Q(section__in=charges, is_active=True) | Q(pk=chosen or 0)
        ).order_by("section", "position", "name")
        self.fields["expense_line"].label_from_instance = lambda line: f"{line.get_section_display()} › {line.name}"
        self.fields["expense_from"].required = False  # not given: «Услуги» and «Прочие»

    def clean_expense_from(self):
        return self.cleaned_data.get("expense_from") or DtKtRow.ExpenseFrom.ALL
        self.fields["company"].queryset = Company.objects.filter(is_own=False).order_by("name")

    def clean_opening(self):
        return self.cleaned_data["opening"] or Decimal(0)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("company_code") is not None and cleaned.get("line"):
            raise forms.ValidationError(_("Its money comes from a company code or from a report line, not both."))
        return cleaned


ENTRY_KINDS = (EntryKind.WAREHOUSE, EntryKind.SERVICES, EntryKind.VAT, EntryKind.OTHER)


class DtKtEntriesForm(BootstrapFormMixin, forms.Form):
    """A row's month besides money: debit and credit of each kind, and the exchange difference."""

    warehouse_auto = forms.BooleanField(
        label=_("Warehouse from the system"),
        required=False,
        help_text=_("Shipments, returns and material receipts of the month, instead of the figures typed here."),
    )
    fx = SignedMoneyField(
        label=_("Exchange difference"), required=False, help_text=_("Subtracted from the closing, as on the sheet.")
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for kind in ENTRY_KINDS:
            label = EntryKind(kind).label
            self.fields[f"{kind}_debit"] = MoneyField(label=f"{label}: {_('debit')}", required=False, min_value=0)
            self.fields[f"{kind}_credit"] = MoneyField(label=f"{label}: {_('credit')}", required=False, min_value=0)
            for side in ("debit", "credit"):
                self.fields[f"{kind}_{side}"].widget.attrs["class"] = "form-control form-control-sm text-end"

    def kinds(self):
        """[(label, debit field, credit field)] for the template."""
        return [(EntryKind(kind).label, self[f"{kind}_debit"], self[f"{kind}_credit"]) for kind in ENTRY_KINDS]


class DtKtUploadForm(HandbookUploadForm):
    """The month's balance workbook (with its «ДтКт-Сырье» and «Дт-Кт Внутр.Гр.» sheets) to load."""

    month = MonthField(label=_("Month"), required=False, help_text=_("Empty: the month the workbook says."))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["file"].label = _("Balance workbook (.xlsx)")


class CompensationUploadForm(HandbookUploadForm):
    """The month's «Компенсация» workbook (its «Лист1»): distributors, their agents and the four compensations."""

    month = MonthField(label=_("Month"), required=False, help_text=_("Empty: the month in the file's name."))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["file"].label = _("Compensation workbook (.xlsx)")


class CompensationForm(BootstrapFormMixin, forms.ModelForm):
    """A distributor's compensation for the month: the firm, its share and the three sums besides salaries."""

    month = MonthField(label=_("Month"))
    share = forms.DecimalField(label=_("Its share, %"), min_value=0, max_value=100, decimal_places=2)
    omd = MoneyField(label=_("OMD"), required=False, min_value=0)
    promotions = MoneyField(label=_("Promotions"), required=False, min_value=0)
    defects = MoneyField(label=_("Defects"), required=False, min_value=0)
    salaries_typed = MoneyField(label=_("Agents' pay, typed in"), required=False, min_value=0,
                                help_text=_("Empty: the sum of the agents' pay due."))  # fmt: skip
    sales_typed = MoneyField(label=_("Sales, typed in"), required=False, min_value=0,
                             help_text=_("Empty: the sum of the agents' sales."))  # fmt: skip

    class Meta:
        model = Compensation
        fields = ["month", "region", "company", "name", "share", "salaries_typed", "sales_typed", "omd", "promotions",
                  "defects", "vat_rate", "note"]  # fmt: skip
        widgets = {"company": forms.Select(attrs={"data-searchable": ""})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["company"].queryset = Company.objects.filter(is_own=False).order_by("name")
        self.fields["company"].required = True

    def clean(self):
        data = super().clean()
        for name in ("omd", "promotions", "defects"):
            if data.get(name) is None:
                data[name] = Decimal(0)
        return data
