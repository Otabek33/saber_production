"""Goods bought for resale (Saber Water): no recipe; a purchase brings them into stock at its price without VAT, they
cost that when sold, and the supplier is owed them in «Дт-Кт»."""

import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from finance_saber.cashbook.models import Company, ExchangeRate
from finance_saber.production.models import Product, ProductMove, ProductPurchase, product_stock
from finance_saber.reporting import stock_zone
from finance_saber.settlements import dtkt

D = Decimal
OCT = datetime.date(2026, 10, 1)


@pytest.fixture
def water(db):
    ExchangeRate.objects.create(date=OCT, rate=D(12000))
    product = Product.objects.create(name="Т Saber Water", volume=D("0.33"), is_bought=True)
    supplier = Company.objects.create(name="ООО Вода", inn="777", report_code=D(555))
    return product, supplier


def test_a_purchase_brings_the_goods_in_at_its_price_without_vat(client, technologist, water):
    product, supplier = water
    client.force_login(technologist)
    url = reverse("production:purchases")
    data = {"date": "2026-10-05", "supplier": supplier.pk, "number": "Н-1", "product": product.pk, "quantity": 1000,
            "amount": "13440000", "vat_rate": "12", "note": ""}  # fmt: skip
    assert client.post(url, data).status_code == 302
    purchase = ProductPurchase.objects.get()
    assert purchase.net == D(12_000_000) and purchase.vat == D(1_440_000)
    move = ProductMove.objects.get(kind=ProductMove.Kind.PURCHASE)
    assert move.quantity == 1000 and move.price_usd == D(1)  # 12 000 UZS a bottle without VAT = $1
    assert product_stock()[product.pk] == 1000
    line = next(line for line in stock_zone.build(OCT).goods.lines if line.item == product)
    assert line.income.quantity == 1000 and line.income.usd == D(1000) and line.price == D(1)
    # «Дт-Кт»: the supplier is owed $1 000 for the goods and $120 VAT.
    owed = dtkt.documents(OCT)[D(555)]
    assert owed["warehouse"][1] == D(1000) and owed["vat"][1] == D(120)
    # Cancelled: out of stock, still listed; restored: back.
    client.post(reverse("production:purchase_cancel", args=[purchase.pk]))
    assert product.pk not in product_stock() or product_stock()[product.pk] == 0
    client.post(reverse("production:purchase_cancel", args=[purchase.pk]))
    assert product_stock()[product.pk] == 1000


def test_bought_goods_are_not_offered_for_production(client, technologist, water):
    product, _supplier = water
    client.force_login(technologist)
    page = client.get(reverse("production:daily"))
    assert f"product_{product.pk}" not in page.context["form"].fields
