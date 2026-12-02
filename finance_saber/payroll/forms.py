from django import forms
from django.utils.translation import gettext_lazy as _

from finance_saber.cashbook.forms import HandbookUploadForm, MoneyField
from finance_saber.core.forms import BootstrapFormMixin
from finance_saber.settlements.forms import MonthField

from .models import DebtEntry, Employee


class PayrollUploadForm(HandbookUploadForm):
    """The month's payroll workbook: every sheet is kept, and the salaries row of «Дт-Кт» credited with it."""

    month = MonthField(label=_("Month"), required=False, help_text=_("Empty: the month the workbook's sheet names."))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["file"].label = _("Payroll workbook (.xlsx)")


class DebtEntryForm(BootstrapFormMixin, forms.ModelForm):
    """A loan given to a person (a new borrower, or more to one who owes), or a repayment in cash or by bank."""

    amount = MoneyField(label=_("Amount, UZS"))

    class Meta:
        model = DebtEntry
        fields = ["kind", "employee", "date", "amount", "method", "note"]
        widgets = {
            "kind": forms.HiddenInput,
            "date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "note": forms.TextInput(attrs={"autocomplete": "off"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["employee"].queryset = Employee.objects.order_by("name")
        self.fields["employee"].widget.attrs["data-searchable"] = ""
        self.fields["method"].choices = [choice for choice in DebtEntry.Method.choices
                                         if choice[0] != DebtEntry.Method.SALARY]  # fmt: skip
        self.fields["method"].required = False
        self.fields["kind"].choices = [(DebtEntry.Kind.LOAN, ""), (DebtEntry.Kind.REPAYMENT, "")]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("kind") == DebtEntry.Kind.REPAYMENT and not cleaned.get("method"):
            self.add_error("method", _("Say how it was repaid."))
        if cleaned.get("kind") == DebtEntry.Kind.LOAN:
            cleaned["method"] = ""
        return cleaned
