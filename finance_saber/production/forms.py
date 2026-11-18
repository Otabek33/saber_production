import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django import forms
from django.core.validators import FileExtensionValidator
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
    Material,
    MaterialMove,
    MaterialReceipt,
    MaterialReceiptLine,
    Product,
    ProductionRun,
    ProductShipment,
    ProductShipmentLine,
    RecipeLine,
    RunLine,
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

    def __init__(self, *args, products, initial_quantities=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.products = list(products)
        initial_quantities = initial_quantities or {}
        for product in self.products:
            self.fields[self.field_name(product)] = forms.IntegerField(
                label=product.name,
                min_value=0,
                required=False,
                initial=initial_quantities.get(product.pk) or None,
                widget=forms.NumberInput(attrs={"inputmode": "numeric", "placeholder": "0", "min": 0}),
            )

    @staticmethod
    def field_name(product) -> str:
        return f"product_{product.pk}"

    def rows(self):
        """(product, bound field) pairs for the template."""
        return [(product, self[self.field_name(product)]) for product in self.products]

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
        self.fields["material"].queryset = Material.objects.filter(is_active=True)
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
        label=_("Material"), queryset=Material.objects.filter(is_active=True), widget=forms.Select(attrs=SEARCHABLE)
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


class ReceiptLineForm(PricedLineMixin, BootstrapFormMixin, forms.ModelForm):
    # data-number: app.js groups the digits as they are typed ("1 250,5"), as QuantityField reads them
    quantity = QuantityField(
        label=_("Quantity"), min_value=QUANTITY_STEP, widget=forms.TextInput(attrs={"data-number": "4"})
    )
    price = price_field()

    class Meta:
        model = MaterialReceiptLine
        fields = ["material", "quantity", "price", "amount", "best_before"]
        field_classes = {"amount": MoneyField}
        widgets = {"material": forms.Select(attrs=SEARCHABLE), "amount": forms.TextInput(), "best_before": DATE_WIDGET}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["material"].queryset = Material.objects.filter(is_active=True)
        self._setup_price()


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
        fields = ["customer", "date", "number", "is_return", "note"]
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
        self.fields["item"].queryset = model.objects.filter(is_active=True)
        self.fields["item"].label = model._meta.verbose_name.capitalize()
        self.fields["date"].initial = timezone.localdate()


class MaterialForm(BootstrapFormMixin, forms.ModelForm):
    price = MoneyField(
        label=_("Standard price"),
        required=False,
        min_value=Decimal(0),
        help_text=_("Per unit, with VAT, in the currency beside it. Used only while no receipt has a price."),
    )

    class Meta:
        model = Material
        fields = ["name", "unit", "kind", "best_before", "min_stock", "price", "price_currency", "is_active"]
        labels = {"best_before": _("Shelf life")}
        widgets = {"best_before": DATE_WIDGET}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["price_currency"].required = False  # not given: UZS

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
        fields = ["name", "sales_name", "volume", "position", "is_active"]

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
        self.fields["material"].queryset = Material.objects.filter(is_active=True)

    def clean_allowed_loss(self):
        value = self.cleaned_data.get("allowed_loss")
        return DEFAULT_ALLOWED_LOSS if value is None else value


RecipeFormSet = inlineformset_factory(
    Product, RecipeLine, form=RecipeLineForm, extra=2, can_delete=True, min_num=1, validate_min=True
)


class CalculationForm(BootstrapFormMixin, forms.Form):
    """The production calculation of one product and day: how much was made, and from what."""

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
        return {**super().get_form_kwargs(index), "materials": Material.objects.all()}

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

    def rows(self):
        return [
            (product, self.books.get(product.pk, 0), self[f"counted_{product.pk}"], self[f"opening_{product.pk}"])
            for product in self.products
        ]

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
