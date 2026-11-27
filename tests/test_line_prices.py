"""Receipt and supplier-order lines priced per unit: quantity x price = amount."""

import datetime
from decimal import Decimal

import pytest

from finance_saber.production.forms import ReceiptLineForm
from finance_saber.production.models import Material
from finance_saber.production.order_forms import OrderLineForm

D = Decimal


@pytest.fixture
def sugar(db):
    return Material.objects.create(name="Сахар", unit="кг")


@pytest.mark.parametrize("form_class", [ReceiptLineForm, OrderLineForm])
def test_the_amount_is_quantity_times_price(form_class, sugar):
    data = {"material": sugar.pk, "quantity": "1 250,5", "price": "12 500,25", "amount": "", "status": "ordered",
            "vat_rate": "0"}  # fmt: skip
    form = form_class(data)
    assert form.is_valid(), form.errors
    assert form.cleaned_data["amount"] == D("15631562.63")  # 1250,5 x 12500,25 = 15 631 562,625: half a tiyin up


@pytest.mark.parametrize("form_class", [ReceiptLineForm, OrderLineForm])
def test_a_typed_amount_wins_and_no_price_is_fine(form_class, sugar):
    typed = form_class({"material": sugar.pk, "quantity": "10", "price": "5", "amount": "60", "status": "ordered"})
    assert typed.is_valid() and typed.cleaned_data["amount"] == D(60)
    unpriced = form_class({"material": sugar.pk, "quantity": "10", "price": "", "amount": "", "status": "ordered"})
    assert unpriced.is_valid() and unpriced.cleaned_data["amount"] == 0


def test_a_saved_line_shows_its_price(sugar):
    from finance_saber.cashbook.models import Company
    from finance_saber.production.models import MaterialReceipt

    receipt = MaterialReceipt.objects.create(
        supplier=Company.objects.create(name="ООО Сахар", inn="1"), number="1", date=datetime.date(2026, 11, 1)
    )
    line = receipt.lines.create(material=sugar, quantity=D(8), amount=D(112))  # 100 + 12% VAT
    initial = ReceiptLineForm(instance=line).initial
    assert (initial["price"], initial["net"], initial["vat"], initial["vat_rate"]) == ("12.5", "100", "12", "12")


def test_a_receipt_line_as_in_1c_price_without_vat_then_vat_and_total(sugar):
    """10 kg at 1 000 without VAT: amount 10 000, VAT 12% 1 200, total 11 200; the amount without VAT alone too."""
    by_price = ReceiptLineForm({"material": sugar.pk, "quantity": "10", "price": "1 000", "vat_rate": "12"})
    assert by_price.is_valid(), by_price.errors
    assert by_price.cleaned_data["amount"] == D(11200)
    by_net = ReceiptLineForm({"material": sugar.pk, "quantity": "10", "net": "10 000", "vat_rate": "12"})
    assert by_net.is_valid() and by_net.cleaned_data["amount"] == D(11200)
    without = ReceiptLineForm({"material": sugar.pk, "quantity": "10", "price": "1 000", "vat_rate": "0"})
    assert without.is_valid() and without.cleaned_data["amount"] == D(10000)
    line = by_price.save(commit=False)
    assert (line.vat, line.net, line.net_price) == (D(1200), D(10000), D(1000))


def test_the_receipt_page_has_the_price_column_and_a_total(client, user):
    from django.urls import reverse

    client.force_login(user)
    content = client.get(reverse("production:material_receipt")).content.decode()
    assert "Цена без НДС" in content and 'data-line-role="price"' in content and "data-lines-total" in content
    assert 'data-line-role="vat-rate"' in content and 'data-line-role="vat"' in content and "data-lines-vat" in content
