from django import forms

from finance_saber.core.forms import BootstrapFormMixin

from .models import ReportLine


class ReportLineForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = ReportLine
        fields = ["section", "group", "name", "code", "accrual", "position", "is_active"]
