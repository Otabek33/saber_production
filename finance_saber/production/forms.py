import datetime
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django import forms
from django.core.validators import FileExtensionValidator
from django.db.models import Q
from django.forms import formset_factory, inlineformset_factory
from django.forms.formsets import DELETION_FIELD_NAME
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from finance_saber.cashbook.forms import MoneyField
from finance_saber.cashbook.models import Company
from finance_saber.core.forms import BootstrapFormMixin

from .models import (
    DEFAULT_ALLOWED_LOSS,
    QUANTITY_STEP,
    VAT_RATE,
    ExciseGroup,
    ExciseRate,
    LandedCost,
    LandedRule,
    Material,
    MaterialMove,
    MaterialReceipt,
    MaterialReceiptLine,
    Product,
    ProductionRun,
    ProductPurchase,
    ProductShipment,
    ProductShipmentLine,
    RecipeLine,
    RunLine,
    ServiceTariff,
    TransferPrice,
)
from .periods import OpenPeriodFormMixin

DATE_WIDGET = forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
SEARCHABLE = {"data-searchable": ""}  # production.js turns these selects into Select2


class QuantityField(MoneyField):
    """A quantity typed like "1 250,5" or "0,125", with up to 4 decimals.

    Unlike amounts, a lone comma is always the decimal mark ("0,125" kg is 0.125, not 125):
    thousands are grouped by spaces, as app.js formats them while typing.
    """

    def __init__(self, **kwargs):
        kwargs.setdefault("decimal_places", 4)
        super().__init__(**kwargs)

    def to_python(self, value):
        if isinstance(value, str):
            text = re.sub(r"[\s  ']", "", value)
            if text.count(",") == 1 and "." not in text:
                value = text.replace(",", ".")
        return super().to_python(value)


class NormField(forms.DecimalField):
    """A norm or small quantity: "0,04752", "0.04752", "105,6" or a fraction like "1/12".

    Unlike amounts, a comma is always the decimal separator here (norms have no
    thousands), and spaces are ignored.
    """

    widget = forms.TextInput  # number inputs reject commas and fractions

    def __init__(self, **kwargs):
        kwargs.setdefault("max_digits", 20)
        kwargs.setdefault("decimal_places", 10)
        kwargs.setdefault("min_value", Decimal(0))
        super().__init__(**kwargs)

    def widget_attrs(self, widget):
        attrs = super().widget_attrs(widget)
        attrs.pop("step", None)
        attrs.update({"inputmode": "decimal", "autocomplete": "off"})
        return attrs

    def to_python(self, value):
        if isinstance(value, str):
            value = re.sub(r"[\s\u00a0\u202f']", "", value).replace(",", ".")
            fraction = re.fullmatch(r"(\d+(?:\.\d+)?)/(\d+(?:\.\d+)?)", value)
            if fraction:
                try:
                    numerator, denominator = Decimal(fraction[1]), Decimal(fraction[2])
                except InvalidOperation:
                    raise forms.ValidationError(self.error_messages["invalid"], code="invalid") from None
                if not denominator:
                    raise forms.ValidationError(self.error_messages["invalid"], code="invalid")
                step = Decimal(1).scaleb(-self.decimal_places)
                value = str((numerator / denominator).quantize(step, rounding=ROUND_HALF_UP))
        return super().to_python(value)


def plain(value: Decimal | None) -> str:
    """A decimal without trailing zeros, as typed: 0.0475200000 -> "0.04752", 103.0000 -> "103"."""
    if value is None:
        return ""
    text = format(value.normalize(), "f")
    return text


class DayForm(BootstrapFormMixin, forms.Form):
    """Pick the production day to show or fill in."""

    date = forms.DateField(label=_("Date"), widget=DATE_WIDGET)


class DailyProductionForm(BootstrapFormMixin, forms.Form):
    """One quantity per active product for a day, like a column of the Warehouse sheet."""

    def __init__(self, *args, products, initial_quantities=None, initial_contractors=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.products = list(products)
        initial_quantities = initial_quantities or {}
        initial_contractors = initial_contractors or {}
        # Who bottles it: the contractors with a service tariff (ServiceTariff), and any already chosen.
        from .tariffs import Tariffs

        contractors = Company.objects.filter(
            Q(pk__in=Tariffs().contractors()) | Q(pk__in=[pk for pk in initial_contractors.values() if pk])
        ).order_by("name")  # fmt: skip
        for product in self.products:
            self.fields[self.field_name(product)] = forms.IntegerField(
                label=product.name,
                min_value=0,
                required=False,
                initial=initial_quantities.get(product.pk) or None,
                widget=forms.NumberInput(attrs={"inputmode": "numeric", "placeholder": "0", "min": 0}),
            )
            self.fields[self.contractor_name(product)] = forms.ModelChoiceField(
                label=_("Bottled by"), queryset=contractors, required=False, empty_label="—",
                initial=initial_contractors.get(product.pk),
                widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
            )  # fmt: skip

    @staticmethod
    def contractor_name(product) -> str:
        return f"contractor_{product.pk}"

    def contractors(self) -> dict:
        """{product: who bottled it, or None}."""
        return {product: self.cleaned_data.get(self.contractor_name(product)) for product in self.products}

    @staticmethod
    def field_name(product) -> str:
        return f"product_{product.pk}"

    def rows(self):
        """(product, quantity field, contractor field) for the template."""
        return [(product, self[self.field_name(product)], self[self.contractor_name(product)])
                for product in self.products]  # fmt: skip

    def quantities(self) -> dict:
        return {product: self.cleaned_data.get(self.field_name(product)) or 0 for product in self.products}


class MaterialMoveForm(OpenPeriodFormMixin, BootstrapFormMixin, forms.ModelForm):
    """A material movement entered by hand; ``kind`` and ``sign`` (+1 in, −1 out) say what it is."""

    quantity = QuantityField(label=_("Quantity"))

    class Meta:
        model = MaterialMove
        fields = ["date", "material", "quantity", "note"]
        widgets = {"date": DATE_WIDGET, "material": forms.Select(attrs=SEARCHABLE)}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = Material.objects.goods().filter(is_active=True)
        self.fields["date"].initial = timezone.localdate()


def rate_on(date) -> Decimal | None:
    """The USD exchange rate on that day (the latest one from it back), if there is one."""
    from finance_saber.cashbook.models import ExchangeRate

    rate = ExchangeRate.objects.filter(date__lte=date).order_by("-date").first()
    return rate.rate if rate else None


class MaterialReceiptForm(OpenPeriodFormMixin, BootstrapFormMixin, forms.ModelForm):
    """The receipt document's header: who it came from, when, the supplier's invoice number and currency."""

    rate = QuantityField(
        label=_("Exchange rate"),
        required=False,
        min_value=Decimal("0.0001"),
        widget=forms.TextInput(attrs={"data-number": "4"}),
        help_text=_("UZS per 1 unit of the currency, on the receipt's date."),
    )

    class Meta:
        model = MaterialReceipt
        fields = ["supplier", "date", "number", "currency", "rate", "note"]
        # data-choose-first: production.js shows the material lines once a supplier is chosen;
        # data-receipt-currency: it shows the rate, and the currency over the amounts, once one is chosen.
        widgets = {
            "date": DATE_WIDGET,
            "supplier": forms.Select(attrs={**SEARCHABLE, "data-choose-first": ""}),
            "currency": forms.Select(attrs={"data-receipt-currency": ""}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Suppliers are the companies of Cash desk › Companies, other than our own.
        self.fields["supplier"].queryset = Company.objects.filter(is_own=False).order_by("name")
        self.fields["supplier"].empty_label = _("Choose a supplier")
        # Today by default. Not field.initial: with an instance, its empty date would win.
        self.initial["date"] = self.initial.get("date") or timezone.localdate()
        # The Central Bank's USD rate of the day, ready for a USD invoice.
        if not self.initial.get("rate"):  # a new receipt's own rate is empty: that mustn't win
            self.initial["rate"] = rate_on(self.initial["date"])
        self.fields["currency"].required = False  # not given: UZS

    def clean_currency(self):
        return self.cleaned_data.get("currency") or "UZS"

    def clean_rate(self):
        currency, rate = self.cleaned_data.get("currency"), self.cleaned_data.get("rate")
        if currency == "UZS":
            return None
        if rate is None and currency == "USD" and self.cleaned_data.get("date"):
            rate = rate_on(self.cleaned_data["date"])
        if rate is None:
            raise forms.ValidationError(_("Give the rate: UZS per 1 %(currency)s.") % {"currency": currency})
        return rate

    def clean_number(self):
        # Kept in capitals, so "нк-101" and "НК-101" are one number on any database (SQLite
        # compares Cyrillic case-sensitively) and the unique constraint catches a duplicate.
        return " ".join(self.cleaned_data["number"].split()).upper()

    def clean(self):
        cleaned = super().clean()
        supplier, number = cleaned.get("supplier"), cleaned.get("number")
        duplicate = MaterialReceipt.objects.posted().filter(supplier=supplier, number=number)
        if supplier and number and duplicate.exclude(pk=self.instance.pk).exists():
            self.add_error(
                "number",
                _("This supplier's document № %(number)s is already entered.") % {"number": number},
            )
        return cleaned


class MaterialAnalysisForm(BootstrapFormMixin, forms.Form):
    """The material analysis page's question: this material, this much of it (its stock if left empty)."""

    material = forms.ModelChoiceField(
        label=_("Material"),
        queryset=Material.objects.goods().filter(is_active=True),
        widget=forms.Select(attrs=SEARCHABLE),
    )
    amount = QuantityField(
        label=_("Amount"),
        required=False,
        min_value=Decimal(0),
        widget=forms.TextInput(attrs={"data-number": "4"}),
        help_text=_("Empty: the stock now. Type any amount to try it."),
    )
    transit = forms.BooleanField(label=_("Add goods in transit"), required=False)
    with_loss = forms.BooleanField(
        label=_("Norms with the allowed loss"),
        required=False,
        help_text=_("A margin: each norm plus its allowed loss, %."),
    )


class PricedLineMixin:
    """A document line priced per unit: quantity x price = amount.

    The price isn't stored: the amount is. On the page production.js fills the amount as the
    quantity and price are typed (or the price, when the amount is typed); without it, an empty
    amount is worked out here. A saved line shows its price again (amount / quantity).
    """

    def _setup_price(self):
        self.fields["amount"].required = False  # empty: not priced yet (the amount is 0)
        self.fields["amount"].widget.attrs.update({"data-number": "2", "data-line-role": "amount"})
        self.fields["quantity"].widget.attrs["data-line-role"] = "quantity"
        if not self.instance.pk:
            self.initial["amount"] = None  # a new line starts empty, so an untouched extra line is skipped
        elif self.instance.amount and self.instance.quantity:
            price = (self.instance.amount / self.instance.quantity).quantize(Decimal("0.0001"))
            self.initial["price"] = plain(price)

    def clean(self):
        cleaned = super().clean()
        price, quantity = cleaned.get("price"), cleaned.get("quantity")
        if not cleaned.get("amount") and price and quantity:
            cleaned["amount"] = (price * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return cleaned

    def clean_amount(self):
        return self.cleaned_data.get("amount") or Decimal(0)


def price_field():
    return QuantityField(
        label=_("Price per unit"),
        required=False,
        min_value=Decimal(0),
        widget=forms.TextInput(attrs={"data-number": "4", "data-line-role": "price"}),
    )


VAT_CHOICES = [("12", "12%"), ("0", _("0% (without VAT)"))]
CENT = Decimal("0.01")


class ReceiptLineForm(BootstrapFormMixin, forms.ModelForm):
    """A material of the receipt, as on the supplier's invoice and in 1C: quantity, price and amount without VAT,
    the VAT rate and the VAT, and the total with it.

    Only the total with VAT (``amount``) and the rate are stored; the rest follows from them. On the page
    production.js fills the others as any one is typed; without it, an empty total is worked out here from
    the amount without VAT, else quantity × price.
    """

    quantity = QuantityField(
        label=_("Quantity"), min_value=QUANTITY_STEP,
        widget=forms.TextInput(attrs={"data-number": "4", "data-line-role": "quantity"}),
    )  # fmt: skip
    price = QuantityField(
        label=_("Price without VAT"), required=False, min_value=Decimal(0),
        widget=forms.TextInput(attrs={"data-number": "4", "data-line-role": "price"}),
    )  # fmt: skip
    net = MoneyField(
        label=_("Amount without VAT"), required=False, min_value=Decimal(0),
        widget=forms.TextInput(attrs={"data-number": "2", "data-line-role": "net"}),
    )  # fmt: skip
    vat_rate = forms.TypedChoiceField(
        label=_("VAT, %"), choices=VAT_CHOICES, coerce=Decimal, initial="12", required=False, empty_value=VAT_RATE,
        widget=forms.Select(attrs={"data-line-role": "vat-rate"}),
    )  # fmt: skip
    vat = MoneyField(
        label=_("VAT"), required=False, min_value=Decimal(0),
        widget=forms.TextInput(attrs={"data-number": "2", "data-line-role": "vat", "readonly": "", "tabindex": "-1"}),
    )  # fmt: skip

    class Meta:
        model = MaterialReceiptLine
        fields = ["material", "quantity", "price", "net", "vat_rate", "vat", "amount", "best_before"]
        field_classes = {"amount": MoneyField}
        labels = {"amount": _("Total with VAT")}
        widgets = {"material": forms.Select(attrs=SEARCHABLE), "best_before": DATE_WIDGET,
                   "amount": forms.TextInput(attrs={"data-number": "2", "data-line-role": "amount"})}  # fmt: skip

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = Material.objects.goods().filter(is_active=True) | Material.objects.filter(
            pk=self.initial.get("material") or self.instance.material_id or 0
        )
        self.fields["amount"].required = False  # empty: not priced yet (the amount is 0)
        line = self.instance
        if line.pk:
            self.initial["vat_rate"] = f"{line.vat_rate.normalize():f}"
        if not line.pk:
            self.initial["amount"] = None  # a new line starts empty, so an untouched extra line is skipped
        elif line.amount and line.quantity:
            amount = line.currency_amount if line.receipt_id and line.receipt.in_foreign_currency else line.amount
            vat = line.vat_in(amount, line.vat_rate)
            price = ((amount - vat) / line.quantity).quantize(Decimal("0.0001"))
            self.initial.update({"net": plain(amount - vat), "vat": plain(vat), "amount": plain(amount),
                                 "price": plain(price)})  # fmt: skip

    def clean(self):
        cleaned = super().clean()
        rate = cleaned.get("vat_rate") or Decimal(0)
        quantity, price, net = cleaned.get("quantity"), cleaned.get("price"), cleaned.get("net")
        if not cleaned.get("amount"):
            if not net and price and quantity:
                net = price * quantity
            if net:
                cleaned["amount"] = (net * (100 + rate) / 100).quantize(CENT, rounding=ROUND_HALF_UP)
        cleaned["amount"] = cleaned.get("amount") or Decimal(0)
        return cleaned


class BaseDocumentLineFormSet(forms.BaseInlineFormSet):
    """A document's lines: removable anywhere (production.js), each item on one line only."""

    item_field = "material"
    duplicate_message = _("%(item)s is already in this receipt: add its quantity to one line.")

    def add_fields(self, form, index):
        super().add_fields(form, index)
        # A removed line stays in the page, hidden, with DELETE set by production.js: the
        # formset then skips it, so lines can be removed anywhere without renumbering forms.
        form.fields[DELETION_FIELD_NAME].widget = forms.HiddenInput(attrs={"data-delete": ""})

    def clean(self):
        # Before Django's own unique check, so a repeated item gets this message on its line.
        seen = set()
        for form in self.forms:
            if self._should_delete_form(form):
                continue
            item = form.cleaned_data.get(self.item_field) if form.has_changed() else None
            if item is None:
                continue
            if item in seen:
                form.add_error(self.item_field, self.duplicate_message % {"item": item})
            seen.add(item)
        super().clean()

    def items(self) -> dict:
        """{item: quantity} of the lines kept (for checking stock before saving)."""
        return {
            form.cleaned_data[self.item_field]: form.cleaned_data["quantity"]
            for form in self.forms
            if form.has_changed() and not self._should_delete_form(form) and form.cleaned_data.get(self.item_field)
        }


ReceiptLineFormSet = inlineformset_factory(
    MaterialReceipt,
    MaterialReceiptLine,
    form=ReceiptLineForm,
    formset=BaseDocumentLineFormSet,
    extra=2,
    can_delete=True,
    min_num=1,
    validate_min=True,
)


class MaterialWriteOffForm(MaterialMoveForm):
    kind, sign = MaterialMove.Kind.WRITE_OFF, -1

    class Meta(MaterialMoveForm.Meta):
        labels = {"note": _("Reason")}


class ShipmentForm(OpenPeriodFormMixin, BootstrapFormMixin, forms.ModelForm):
    """The shipment document's header: the customer (a company of the handbook), its date and waybill number."""

    class Meta:
        model = ProductShipment
        fields = ["customer", "date", "number", "is_return", "is_export", "note"]
        # data-choose-first: production.js shows the product lines once a customer is chosen
        widgets = {"date": DATE_WIDGET, "customer": forms.Select(attrs={**SEARCHABLE, "data-choose-first": ""})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Customers are the companies of Cash desk › Companies, other than our own.
        self.fields["customer"].queryset = Company.objects.filter(is_own=False).order_by("name")
        self.fields["customer"].empty_label = _("Choose a customer")
        # Today by default. Not field.initial: with an instance, its empty date would win.
        self.initial["date"] = self.initial.get("date") or timezone.localdate()

    def clean_number(self):
        return " ".join(self.cleaned_data["number"].split()).upper()  # capitals: one number on any database

    def clean(self):
        cleaned = super().clean()
        number = cleaned.get("number")
        used = ProductShipment.objects.posted().filter(number=number).exclude(pk=self.instance.pk)
        if number and used.exists():
            self.add_error("number", _("Waybill № %(number)s is already used.") % {"number": number})
        return cleaned


class ShipmentLineForm(BootstrapFormMixin, forms.ModelForm):
    # data-number: app.js groups the digits as they are typed ("12 000")
    quantity = QuantityField(
        label=_("Quantity"), decimal_places=0, min_value=1, widget=forms.TextInput(attrs={"data-number": "0"})
    )

    class Meta:
        model = ProductShipmentLine
        fields = ["product", "quantity", "amount"]
        field_classes = {"amount": MoneyField}
        widgets = {"product": forms.Select(attrs=SEARCHABLE), "amount": forms.TextInput(attrs={"data-number": "2"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["product"].queryset = Product.objects.filter(is_active=True)
        self.fields["amount"].required = False  # empty: no price (the amount is 0)
        if not self.instance.pk:
            self.initial["amount"] = None  # a new line starts empty, so an untouched extra line is skipped

    def clean_amount(self):
        return self.cleaned_data.get("amount") or Decimal(0)


class BaseShipmentLineFormSet(BaseDocumentLineFormSet):
    item_field = "product"
    duplicate_message = _("%(item)s is already in this shipment: add its quantity to one line.")


ShipmentLineFormSet = inlineformset_factory(
    ProductShipment,
    ProductShipmentLine,
    form=ShipmentLineForm,
    formset=BaseShipmentLineFormSet,
    extra=2,
    can_delete=True,
    min_num=1,
    validate_min=True,
)


class StockCountForm(OpenPeriodFormMixin, BootstrapFormMixin, forms.Form):
    """A physical stock count: the books are corrected to the counted quantity."""

    date = forms.DateField(label=_("Date"), widget=DATE_WIDGET)
    item = forms.ModelChoiceField(
        label=_("Item"), queryset=Material.objects.none(), widget=forms.Select(attrs=SEARCHABLE)
    )
    counted = QuantityField(label=_("Counted quantity"), min_value=Decimal(0))
    note = forms.CharField(label=_("Note"), required=False, max_length=255)

    def __init__(self, *args, model, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["item"].queryset = (model.objects.goods() if model is Material else model.objects).filter(
            is_active=True
        )
        self.fields["item"].label = model._meta.verbose_name.capitalize()
        self.fields["date"].initial = timezone.localdate()


class MaterialForm(BootstrapFormMixin, forms.ModelForm):
    price = MoneyField(
        label=_("Standard price"),
        required=False,
        min_value=Decimal(0),
        decimal_places=4,  # a can or a lid in USD: 0.1196
        help_text=_("Per unit, with VAT, in the currency beside it. Used only while no receipt has a price."),
    )

    class Meta:
        model = Material
        fields = [
            "name", "unit", "kind", "origin", "report_code", "report_name", "best_before", "min_stock", "price",
            "price_currency", "is_active",
        ]  # fmt: skip
        labels = {"best_before": _("Shelf life")}
        widgets = {"best_before": DATE_WIDGET}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["price_currency"].required = False  # not given: UZS
        if self.instance.kind != Material.Kind.SERVICE:  # services are kept in their own handbook (ServiceForm)
            self.fields["kind"].choices = [c for c in self.fields["kind"].choices if c[0] != Material.Kind.SERVICE]

    def clean_price_currency(self):
        return self.cleaned_data.get("price_currency") or "UZS"

    def clean_price(self):
        return self.cleaned_data["price"] or Decimal(0)


class ProductForm(BootstrapFormMixin, forms.ModelForm):
    # Typed as a number of months. Stored as text ("12 месяцев") because expiry.py reads that text.
    shelf_life_months = forms.IntegerField(
        label=_("Shelf life, months"),
        min_value=1,
        max_value=600,
        required=False,
        widget=forms.NumberInput(attrs={"placeholder": "12"}),
        help_text=_("Number of months, e.g. 12. Stock shows until when each batch is good."),
    )

    class Meta:
        model = Product
        fields = ["name", "sales_name", "volume", "position", "is_bought", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .expiry import in_months

        # An existing shelf life shows as months (years x 12; days and weeks are rounded to months).
        self.initial["shelf_life_months"] = in_months(self.instance.shelf_life)

    def clean(self):
        from .expiry import months_text

        cleaned = super().clean()
        months = cleaned.get("shelf_life_months")
        self.instance.shelf_life = months_text(months) if months else ""
        return cleaned


class RecipeLineForm(BootstrapFormMixin, forms.ModelForm):
    quantity_per_unit = NormField(label=_("Norm per unit"), min_value=Decimal("0.0000000001"))
    allowed_loss = NormField(
        label=_("Allowed loss, %"), max_digits=5, decimal_places=2, max_value=Decimal(100), required=False
    )

    class Meta:
        model = RecipeLine
        fields = ["material", "quantity_per_unit", "allowed_loss", "position"]
        widgets = {"material": forms.Select(attrs=SEARCHABLE)}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = Material.objects.goods().filter(
            is_active=True
        )  # services: Production › Services

    def clean_allowed_loss(self):
        value = self.cleaned_data.get("allowed_loss")
        return DEFAULT_ALLOWED_LOSS if value is None else value


RecipeFormSet = inlineformset_factory(
    Product, RecipeLine, form=RecipeLineForm, extra=2, can_delete=True, min_num=1, validate_min=True
)


class CalculationForm(BootstrapFormMixin, forms.Form):
    """The production calculation of one product and day: how much was made, and from what."""

    contractor = forms.ModelChoiceField(
        label=_("Bottled by"), queryset=Company.objects.none(), required=False, empty_label="—",
        help_text=_("Its service tariff prices the bottling and marking; that much is owed to it."),
    )  # fmt: skip

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .tariffs import Tariffs

        chosen = self.initial.get("contractor")
        self.fields["contractor"].queryset = Company.objects.filter(
            Q(pk__in=Tariffs().contractors()) | Q(pk=chosen or 0)
        ).order_by("name")

    quantity = forms.IntegerField(
        label=_("Finished product, units"),
        min_value=1,
        widget=forms.NumberInput(attrs={"inputmode": "numeric", "min": 1, "data-calc": "quantity"}),
    )
    batch_quantity = forms.IntegerField(
        label=_("Brewed, units"),
        min_value=1,
        required=False,
        help_text=_("Drink prepared, in units; raw materials are written off by it. Empty: same as finished."),
        widget=forms.NumberInput(attrs={"inputmode": "numeric", "min": 1, "data-calc": "batch"}),
    )


class CalculationLineForm(BootstrapFormMixin, forms.Form):
    """A line of the calculation: raw materials take their norm per 1000 l, packaging per unit."""

    material = forms.ModelChoiceField(
        label=_("Material"),
        queryset=Material.objects.none(),
        widget=forms.Select(attrs={**SEARCHABLE, "data-calc": "material"}),
    )
    norm = NormField(label=_("Norm"), widget=forms.TextInput(attrs={"data-calc": "norm"}))
    defect = NormField(
        label=_("Production defect"),
        max_digits=18,
        decimal_places=4,
        required=False,
        widget=forms.TextInput(attrs={"data-calc": "defect", "placeholder": "0"}),
    )
    # The norm's use is its placeholder (production.js), counted as norms and units are typed;
    # a figure typed here is what was really used and is written off instead. Empty: the norm.
    used = NormField(
        label=_("Use by norm"),
        max_digits=18,
        decimal_places=4,
        required=False,
        widget=forms.TextInput(attrs={"data-calc": "use", "class": "text-end", "autocomplete": "off"}),
    )
    # Shown under the defect once one is typed (production.js); needed with a defect.
    defect_reason = forms.ChoiceField(
        label=_("Defect reason"),
        choices=[("", _("Why?")), *RunLine.DefectReason.choices],
        required=False,
        widget=forms.Select(
            attrs={"class": "form-select form-select-sm mt-1", "data-defect-reason": "", "hidden": True}
        ),
    )
    allowed_loss = NormField(
        label=_("Allowed loss, %"),
        max_digits=5,
        decimal_places=2,
        max_value=Decimal(100),
        required=False,
        widget=forms.TextInput(attrs={"data-calc": "allowed", "placeholder": "2"}),
    )

    def __init__(self, *args, materials=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = materials if materials is not None else Material.objects.all()

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("defect") and not cleaned.get("defect_reason") and not cleaned.get("DELETE"):
            self.add_error("defect_reason", _("Choose why it was scrapped."))
        return cleaned


class BaseCalculationLineFormSet(forms.BaseFormSet):
    def __init__(self, *args, product: Product, **kwargs):
        self.product = product
        super().__init__(*args, **kwargs)

    def get_form_kwargs(self, index):
        return {**super().get_form_kwargs(index), "materials": Material.objects.goods()}

    def clean(self):
        seen = set()
        for form in self.forms:
            if not form.cleaned_data or form.cleaned_data.get("DELETE") or not form.cleaned_data.get("material"):
                continue
            material = form.cleaned_data["material"]
            if material in seen:
                form.add_error("material", _("This material is already in the calculation."))
            seen.add(material)

    def per_unit(self, material: Material, norm: Decimal) -> Decimal:
        """Norm per unit (can): raw materials are entered per 1000 l of drink."""
        if material.kind == Material.Kind.RAW:
            norm = norm * self.product.volume / 1000
        return norm.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)

    def lines(self):
        from .services import CalculationLine

        return [
            CalculationLine(
                material=form.cleaned_data["material"],
                quantity_per_unit=self.per_unit(form.cleaned_data["material"], form.cleaned_data["norm"]),
                defect=form.cleaned_data.get("defect") or Decimal(0),
                defect_reason=form.cleaned_data.get("defect_reason") or "",
                used=form.cleaned_data.get("used"),
                allowed_loss=(
                    form.cleaned_data["allowed_loss"]
                    if form.cleaned_data.get("allowed_loss") is not None
                    else DEFAULT_ALLOWED_LOSS
                ),
            )
            for form in self.forms
            if form.cleaned_data and not form.cleaned_data.get("DELETE") and form.cleaned_data.get("material")
        ]

    @staticmethod
    def initial_for(product: Product, lines) -> list[dict]:
        """Initial rows from a run's or recipe's lines, with raw norms shown per 1000 l."""
        rows = []
        for line in lines:
            if line.material.kind == Material.Kind.SERVICE:  # shown apart: the product's services, priced by tariff
                continue
            norm = line.quantity_per_unit
            if line.material.kind == Material.Kind.RAW:
                norm = (norm * 1000 / product.volume).quantize(Decimal("0.0000001"), rounding=ROUND_HALF_UP)
            rows.append(
                {
                    "material": line.material,
                    "norm": plain(norm),
                    "defect": plain(line.defect) if line.defect else "",
                    "defect_reason": getattr(line, "defect_reason", ""),
                    "used": plain(line.used) if getattr(line, "used", None) is not None else "",
                    "allowed_loss": plain(line.allowed_loss),
                }
            )
        return rows


CalculationLineFormSet = formset_factory(
    CalculationLineForm, formset=BaseCalculationLineFormSet, extra=0, can_delete=True, min_num=1, validate_min=True
)


MAX_WORKBOOK_SIZE = 20 * 1024 * 1024
XLSX_WIDGET = forms.ClearableFileInput(attrs={"accept": ".xlsx"})


class WorkbookField(forms.FileField):
    """An uploaded .xlsx workbook; it is read in memory and never stored on the server."""

    default_validators = [FileExtensionValidator(["xlsx"])]

    def __init__(self, **kwargs):
        super().__init__(widget=XLSX_WIDGET, **kwargs)

    def clean(self, *args, **kwargs):
        file = super().clean(*args, **kwargs)
        if file and file.size > MAX_WORKBOOK_SIZE:
            raise forms.ValidationError(_("The file is too large (over 20 MB)."))
        return file


class ImportForm(BootstrapFormMixin, forms.Form):
    """Production data from Excel: the report workbook (Сбор) and the finance workbook (Warehouse)."""

    recipes = WorkbookField(
        label=_("Report workbook (sheet Сбор)"),
        help_text=_("Recipes, and the materials list with stock in columns W–AA."),
    )
    warehouse = WorkbookField(
        label=_("Finance workbook (sheet Warehouse)"),
        help_text=_("Products and units produced per day."),
    )
    stock_date = forms.DateField(
        label=_("Stock counted on"),
        widget=DATE_WIDGET,
        help_text=_("Date of the stock column in Сбор; it becomes the opening balance."),
    )
    dry_run = forms.BooleanField(label=_("Only check, don't save"), required=False, initial=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["stock_date"].initial = timezone.localdate()


class LocalReceiptsUploadForm(BootstrapFormMixin, forms.Form):
    """The local receipts journal kept from 1C: the «Местный» sheet of «БАЛАНС», or a 1C export with its headings."""

    file = WorkbookField(label=_("Local receipts journal (.xlsx)"))
    month = forms.DateField(
        label=_("Month"),
        required=False,
        widget=forms.DateInput(attrs={"type": "month"}, format="%Y-%m"),
        input_formats=["%Y-%m", "%Y-%m-%d"],
        help_text=_("Only this month's invoices. Empty: every month in the file."),
    )
    dry_run = forms.BooleanField(label=_("Only check, don't save"), required=False, initial=True)


class RecipeUploadForm(BootstrapFormMixin, forms.Form):
    """A recipes workbook (from the Download Excel button or export_recipes) to load."""

    file = WorkbookField(label=_("Recipes workbook (.xlsx)"))
    dry_run = forms.BooleanField(label=_("Only check, don't save"), required=False, initial=True)


class MaterialUploadForm(BootstrapFormMixin, forms.Form):
    """Materials from an uploaded workbook or the project's file, with their stock as opening balances if asked."""

    file = WorkbookField(label=_("Materials workbook (.xlsx)"), required=False)
    opening = forms.BooleanField(
        label=_("Load the «Остаток» column as opening balances"),
        required=False,
        help_text=_(
            "Only for materials with no stock movements yet. Tick it only if the file's stock is a real count."
        ),
    )
    opening_date = forms.DateField(label=_("Opening balance date"), widget=DATE_WIDGET, required=False)
    dry_run = forms.BooleanField(label=_("Only check, don't save"), required=False, initial=True)

    def __init__(self, *args, use_seed=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.use_seed = use_seed  # the project's file instead of an upload
        self.fields["opening_date"].initial = timezone.localdate()

    def clean(self):
        data = super().clean()
        if not self.use_seed and not data.get("file") and "file" not in self.errors:
            self.add_error("file", _("Choose a file, or load the project's file."))
        if data.get("opening") and not data.get("opening_date"):
            self.add_error("opening_date", _("Give the date of the stock count."))
        return data


# --- Correcting a produced batch --------------------------------------------------------------------


class BatchCorrectionLineForm(BootstrapFormMixin, forms.ModelForm):
    """One material of a produced batch: what was really written off (its defect included).

    The batch's norms stay as recorded; the figure typed is kept as the line's actual use
    (RunLine.used = written off - defect), so the difference to the norm still shows.
    """

    written_off = QuantityField(
        label=_("Written off"), min_value=Decimal(0), widget=forms.TextInput(attrs={"data-number": "4"})
    )

    class Meta:
        model = RunLine
        fields = ["material"]
        widgets = {"material": forms.Select(attrs=SEARCHABLE)}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = Material.objects.all()
        if self.instance.pk:
            self.fields["material"].disabled = True  # a recorded material stays; remove it and add another
            self.initial["written_off"] = plain(self.instance.consumed)
        else:
            self.fields["written_off"].required = False  # an untouched extra line is skipped

    def clean(self):
        cleaned = super().clean()
        written_off = cleaned.get("written_off")
        if written_off is not None and self.instance.pk and written_off < self.instance.defect:
            self.add_error(
                "written_off",
                _("At least the defect, %(defect)s: change the defect on the calculation.")
                % {"defect": plain(self.instance.defect)},
            )
        if not self.instance.pk and cleaned.get("material") and written_off is None:
            self.add_error("written_off", _("How much was written off?"))
        return cleaned


class BaseBatchCorrectionFormSet(BaseDocumentLineFormSet):
    item_field = "material"
    duplicate_message = _("%(item)s is already in this batch: change its quantity on its own line.")

    def clean(self):
        # Recorded lines count even when unchanged: a material added again must be caught here.
        seen, kept = set(), 0
        for form in self.forms:
            if self._should_delete_form(form) or not hasattr(form, "cleaned_data"):
                continue
            material = form.instance.material if form.instance.pk else form.cleaned_data.get("material")
            if material is None:
                continue
            kept += 1
            if material in seen:
                form.add_error("material", self.duplicate_message % {"item": material})
            seen.add(material)
        if not kept:
            raise forms.ValidationError(_("A batch uses at least one material."))


BatchCorrectionFormSet = inlineformset_factory(
    ProductionRun,
    RunLine,
    form=BatchCorrectionLineForm,
    formset=BaseBatchCorrectionFormSet,
    extra=0,
    can_delete=True,
)


class BatchCorrectionForm(BootstrapFormMixin, forms.Form):
    """The batch itself: its units, the drink brewed, or that it wasn't produced at all; and why."""

    quantity = forms.IntegerField(
        label=_("Finished product, units"), min_value=1, widget=forms.NumberInput(attrs={"inputmode": "numeric"})
    )
    batch_quantity = forms.IntegerField(
        label=_("Brewed, units"),
        min_value=1,
        required=False,
        help_text=_("Empty: the same as finished."),
        widget=forms.NumberInput(attrs={"inputmode": "numeric"}),
    )
    cancel = forms.BooleanField(
        label=_("This batch wasn't produced: cancel it"),
        required=False,
        help_text=_("Its materials go back to stock; the batch stays in the history as cancelled."),
    )
    reason = forms.CharField(
        label=_("Why it is corrected"),
        max_length=200,
        widget=forms.TextInput(attrs={"placeholder": _("e.g. produced with last month's recipe")}),
        help_text=_("Kept with the batch and in the action log."),
    )


class ProductOpeningForm(BootstrapFormMixin, forms.Form):
    """Finished goods' opening balance: the day, and per product what was in stock then.

    Per product, ``opening_<id>`` is saved. ``counted_<id>`` (what is on the shelf today) only
    helps: an empty opening is worked out from it, today's count minus what the books say now.
    """

    date = forms.DateField(label=_("Opening balance on"), widget=DATE_WIDGET)

    def __init__(self, *args, products, books, **kwargs):
        super().__init__(*args, **kwargs)
        self.products, self.books = list(products), books
        for product in self.products:
            self.fields[f"opening_{product.pk}"] = forms.IntegerField(
                label=product.name, required=False, min_value=0,
                widget=forms.NumberInput(attrs={"inputmode": "numeric", "placeholder": "0", "data-opening": ""}),
            )  # fmt: skip
            self.fields[f"counted_{product.pk}"] = forms.IntegerField(
                label=product.name, required=False, min_value=0,
                widget=forms.NumberInput(attrs={"inputmode": "numeric", "data-counted": product.pk}),
            )  # fmt: skip
            # What a unit of it cost to make, in USD (it was made before any batch here): the stock
            # report and the margin value it with this until the first batch.
            self.fields[f"cost_{product.pk}"] = forms.DecimalField(
                label=product.name, required=False, min_value=0, max_digits=12, decimal_places=4,
                initial=product.opening_cost,
                widget=forms.TextInput(attrs={"inputmode": "decimal", "placeholder": "0.0000"}),
            )  # fmt: skip

    def rows(self):
        return [
            (product, self.books.get(product.pk, 0), self[f"counted_{product.pk}"], self[f"opening_{product.pk}"],
             self[f"cost_{product.pk}"])
            for product in self.products
        ]  # fmt: skip

    def costs(self) -> dict:
        return {product: self.cleaned_data.get(f"cost_{product.pk}") for product in self.products}

    def clean(self):
        cleaned = super().clean()
        for product in self.products:
            opening, counted = cleaned.get(f"opening_{product.pk}"), cleaned.get(f"counted_{product.pk}")
            if opening is None and counted is not None:
                opening = counted - int(self.books.get(product.pk, 0))
                if opening < 0:
                    self.add_error(
                        f"counted_{product.pk}",
                        _("Less than the books already say (%(books)s): check the shipments, or use a stock count.")
                        % {"books": int(self.books.get(product.pk, 0))},
                    )
                    continue
                cleaned[f"opening_{product.pk}"] = opening
        return cleaned

    def quantities(self) -> dict:
        return {product: self.cleaned_data.get(f"opening_{product.pk}") or 0 for product in self.products}


QUANTITY_BASED = {LandedCost.Kind.AIR, LandedCost.Kind.TRANSPORT_LOCAL}  # by the piece, as the «Импорт» sheet


class LandedHeaderForm(OpenPeriodFormMixin, BootstrapFormMixin, forms.Form):
    """What the costs typed below have in common: the day, the rate, the ГТД, and the receipts they belong to."""

    date = forms.DateField(label=_("Date"), widget=DATE_WIDGET)
    rate = QuantityField(
        label=_("USD rate"), required=False, min_value=Decimal("0.0001"),
        widget=forms.TextInput(attrs={"data-number": "4", "data-landed-rate": ""}),
        help_text=_("UZS per USD, for the costs in USD. Empty: the rate of the date."),
    )  # fmt: skip
    gtd_number = forms.CharField(label=_("ГТД number"), max_length=60, required=False)
    gtd_date = forms.DateField(label=_("ГТД date"), required=False, widget=DATE_WIDGET)
    receipts = forms.ModelMultipleChoiceField(
        label=_("Which deliveries the costs are for"), queryset=MaterialReceipt.objects.none(),
        widget=forms.CheckboxSelectMultiple(attrs={"data-landed-receipt": ""}),
    )  # fmt: skip

    def __init__(self, *args, chosen=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["date"] = self.initial.get("date") or timezone.localdate()
        # The receipts of the last half year, and those chosen already.
        since = timezone.localdate() - datetime.timedelta(days=183)
        self.fields["receipts"].queryset = (
            MaterialReceipt.objects.posted().filter(Q(date__gte=since) | Q(pk__in=list(chosen)))
            .select_related("supplier").order_by("-date", "-id")
        )  # fmt: skip


class LandedRowForm(BootstrapFormMixin, forms.Form):
    """One cost: its kind, amount and currency, whom it is owed and how it is shared out. Empty: skipped."""

    kind = forms.ChoiceField(label=_("Cost"), choices=[("", "—"), *LandedCost.Kind.choices], required=False,
                             widget=forms.Select(attrs={"data-landed": "kind"}))  # fmt: skip
    amount = MoneyField(label=_("Amount"), required=False, widget=forms.TextInput(attrs={"data-landed": "amount"}))
    currency = forms.ChoiceField(label=_("Currency"), choices=[("USD", "USD"), ("UZS", "UZS")], initial="USD",
                                 widget=forms.Select(attrs={"data-landed": "currency"}))  # fmt: skip
    basis = forms.ChoiceField(
        label=_("Shared out"), choices=LandedCost.Basis.choices, initial=LandedCost.Basis.VALUE,
        widget=forms.Select(attrs={"data-landed": "basis"}),
    )  # fmt: skip
    company = forms.ModelChoiceField(label=_("Paid to"), queryset=Company.objects.none(), required=False,
                                     widget=forms.Select(attrs=SEARCHABLE))  # fmt: skip
    note = forms.CharField(label=_("Note"), max_length=255, required=False)

    def __init__(self, *args, automatic=(), **kwargs):
        super().__init__(*args, **kwargs)
        # A kind counted from «Оборот» (LandedRule) isn't offered: typed too, it would count twice. A saved cost
        # of that kind, being edited, keeps it.
        self.automatic = set(automatic) - {self.initial.get("kind")}
        self.fields["kind"].choices = [(value, label) for value, label in self.fields["kind"].choices
                                       if value not in self.automatic]  # fmt: skip
        field = self.fields["company"]
        field.queryset = Company.objects.filter(is_own=False).order_by("name")
        # The list of companies is long: the page sends it once (landed.js fills each row's select from it);
        # a row renders only its own choice. The queryset still checks what is posted.
        chosen = self.data.get(self.add_prefix("company")) if self.is_bound else self.initial.get("company")
        company = Company.objects.filter(pk=chosen).first() if str(chosen or "").isdigit() else None
        choices = [("", "—")] + ([(company.pk, company.name)] if company else [])
        field.widget = forms.Select(attrs={**SEARCHABLE, "data-landed-company": ""}, choices=choices)

    @property
    def filled(self) -> bool:
        return bool(self.is_valid() and self.cleaned_data.get("kind") and self.cleaned_data.get("amount"))

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("kind") and not cleaned.get("amount"):
            self.add_error("amount", _("Type the amount."))
        if cleaned.get("amount") and not cleaned.get("kind"):
            self.add_error("kind", _("Choose what the cost is."))
        return cleaned


class BaseLandedRowFormSet(forms.BaseFormSet):
    def clean(self):
        super().clean()
        if not any(form.cleaned_data.get("kind") and form.cleaned_data.get("amount") for form in self.forms
                   if hasattr(form, "cleaned_data")):  # fmt: skip
            raise forms.ValidationError(_("Type at least one cost."))


def landed_rows(extra: int):
    return formset_factory(LandedRowForm, formset=BaseLandedRowFormSet, extra=extra, max_num=30)


def automatic_kinds() -> set:
    """The cost kinds counted from «Оборот» by an active LandedRule."""
    return set(LandedRule.objects.filter(is_active=True).values_list("kind", flat=True))


class ImportSheetUploadForm(BootstrapFormMixin, forms.Form):
    """The «БАЛАНС» workbook with its «Импорт» sheet: the month's import invoices, costs and ГТД."""

    file = WorkbookField(label=_("Balance workbook (.xlsx)"))
    month = forms.DateField(
        label=_("Month"), widget=forms.DateInput(attrs={"type": "month"}, format="%Y-%m"),
        input_formats=["%Y-%m", "%Y-%m-%d"], help_text=_("The month the «Импорт» sheet is for."),
    )  # fmt: skip
    dry_run = forms.BooleanField(label=_("Only check, don't save"), required=False, initial=True)


class ServiceTariffForm(BootstrapFormMixin, forms.ModelForm):
    """A contractor's price per unit for a service, from a date (Production › Service tariffs)."""

    price = MoneyField(label=_("Price per unit"), min_value=Decimal("0.0001"), decimal_places=4,
                       help_text=_("With VAT, as invoiced, in the currency beside it."))  # fmt: skip

    class Meta:
        model = ServiceTariff
        fields = ["contractor", "service", "price", "currency", "vat_rate", "valid_from", "note"]
        widgets = {"valid_from": DATE_WIDGET}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        chosen = self.instance.contractor_id if self.instance.pk else None
        self.fields["contractor"].queryset = Company.objects.filter(Q(is_own=False) | Q(pk=chosen)).order_by("name")
        self.fields["contractor"].help_text = _("Who bottles or marks: the firm chosen on «Выпуск за день».")
        self.fields["contractor"].widget.attrs.update(SEARCHABLE)  # hundreds of firms: type to find one
        self.fields["service"].queryset = Material.objects.services().order_by("name")
        if not self.instance.pk and not self.initial.get("valid_from"):
            self.initial["valid_from"] = timezone.localdate().replace(day=1)


class ServiceForm(BootstrapFormMixin, forms.ModelForm):
    """A service bought per can — bottling, marking — and the products it is done for (Production › Services).

    The products chosen get it in their recipe at ``norm`` per unit (usually 1): «Выпуск за день» writes it off with
    the batch, the chosen contractor's tariff prices it. Unticking a product takes it out of that recipe; batches
    already made keep theirs."""

    products = forms.ModelMultipleChoiceField(
        label=_("Products"), queryset=Product.objects.none(), required=False,
        widget=forms.SelectMultiple(attrs=SEARCHABLE),
        help_text=_("The products it is done for: it goes into their recipe."),
    )  # fmt: skip
    norm = NormField(label=_("Per unit"), min_value=Decimal("0.0000000001"), initial=1,
                     help_text=_("How many per finished unit (can): usually 1."))  # fmt: skip

    class Meta:
        model = Material
        fields = ["name", "unit", "report_code", "report_name", "is_active"]
        help_texts = {"report_code": _("Its code in «БАЛАНС» › «Зона сборки», if it has a row there.")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.kind = Material.Kind.SERVICE
        used = RecipeLine.objects.filter(material=self.instance) if self.instance.pk else RecipeLine.objects.none()
        chosen = list(used.values_list("product_id", flat=True))
        self.fields["products"].queryset = Product.objects.filter(Q(is_active=True) | Q(pk__in=chosen)).order_by("name")
        if self.instance.pk and not self.is_bound:
            self.initial["products"] = chosen
            norms = list(used.values_list("quantity_per_unit", flat=True))
            if norms:
                self.initial["norm"] = plain(max(set(norms), key=norms.count))  # the usual one
        if not self.instance.pk:
            self.initial.setdefault("unit", "шт")

    def save(self, commit=True):
        service = super().save()
        wanted = set(self.cleaned_data["products"])
        norm = self.cleaned_data["norm"]
        RecipeLine.objects.filter(material=service).exclude(product__in=wanted).delete()
        current = {line.product_id: line for line in RecipeLine.objects.filter(material=service)}
        for product in wanted:
            line = current.get(product.pk)
            if line is None:
                last = product.recipe.order_by("-position").values_list("position", flat=True).first() or 0
                RecipeLine.objects.create(product=product, material=service, quantity_per_unit=norm,
                                          allowed_loss=Decimal(0), position=last + 1)  # fmt: skip
            elif line.quantity_per_unit != norm:
                line.quantity_per_unit = norm
                line.save(update_fields=["quantity_per_unit"])
        return service


class TransferPriceForm(BootstrapFormMixin, forms.ModelForm):
    """A group distributor's price per unit of a product, from a date (Sales › Transfer prices)."""

    price = MoneyField(label=_("Price per unit"), min_value=Decimal("0.01"), decimal_places=2,
                       help_text=_("UZS with VAT, as billed."))  # fmt: skip

    class Meta:
        model = TransferPrice
        fields = ["company", "product", "price", "valid_from", "note"]
        widgets = {"valid_from": DATE_WIDGET}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        chosen = self.instance.company_id if self.instance.pk else None
        self.fields["company"].queryset = Company.objects.filter(Q(is_own=False) | Q(pk=chosen)).order_by("name")
        self.fields["company"].widget.attrs.update(SEARCHABLE)
        self.fields["product"].queryset = Product.objects.order_by("-is_active", "name")
        self.fields["product"].widget.attrs.update(SEARCHABLE)
        if not self.instance.pk and not self.initial.get("valid_from"):
            self.initial["valid_from"] = timezone.localdate().replace(day=1)


class ProductPurchaseForm(OpenPeriodFormMixin, BootstrapFormMixin, forms.ModelForm):
    """Goods bought for resale coming in (Production › Bought goods)."""

    amount = MoneyField(label=_("Total with VAT"), min_value=Decimal(0), help_text=_("UZS, as invoiced."))

    class Meta:
        model = ProductPurchase
        fields = ["date", "supplier", "number", "product", "quantity", "amount", "vat_rate", "note"]
        widgets = {"date": DATE_WIDGET, "supplier": forms.Select(attrs=SEARCHABLE)}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        chosen = self.instance.product_id if self.instance.pk else None
        self.fields["product"].queryset = Product.objects.filter(Q(is_bought=True) | Q(pk=chosen)).order_by("name")
        self.fields["supplier"].queryset = Company.objects.filter(is_own=False).order_by("name")
        if not self.instance.pk:
            self.initial.setdefault("date", timezone.localdate())


class ExciseGroupForm(BootstrapFormMixin, forms.ModelForm):
    """A group of products bearing the same excise per litre (Handbooks › Excise)."""

    class Meta:
        model = ExciseGroup
        fields = ["name", "note", "position"]


class ExciseRateForm(OpenPeriodFormMixin, BootstrapFormMixin, forms.ModelForm):
    """An excise group's rate per litre from a month (Handbooks › Excise): a new rate is a new row."""

    per_liter = MoneyField(label=_("UZS per litre"), min_value=Decimal(0), decimal_places=2,
                           help_text=_("As the tax code sets it, per litre of the drink."))  # fmt: skip
    date = forms.DateField(
        label=_("From the month"), widget=forms.DateInput(attrs={"type": "month"}, format="%Y-%m"),
        input_formats=["%Y-%m", "%Y-%m-%d"], help_text=_("It applies from this month until the next rate."),
    )  # fmt: skip

    class Meta:
        model = ExciseRate
        fields = ["group", "date", "per_liter", "note"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk and not self.initial.get("date"):
            self.initial["date"] = timezone.localdate().replace(day=1)

    def clean_date(self):
        date = self.cleaned_data.get("date")
        if date:
            self.cleaned_data["date"] = date = date.replace(day=1)
        return super().clean_date()
