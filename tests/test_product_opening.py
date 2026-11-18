"""Finished goods' opening balance: dated before the first movement, typed or worked out from today's count."""

import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from finance_saber.cashbook.models import Company
from finance_saber.production import services
from finance_saber.production.models import Product, ProductMove, ProductShipment, product_stock

D = Decimal
DAY = {n: datetime.date(2026, 10, n) for n in range(1, 32)}


@pytest.fixture
def goods(db):
    """Tea: 300 shipped on the 26th with nothing recorded before it (the opening was forgotten): -300."""
    tea = Product.objects.create(name="Чай", volume=D("0.45"))
    juice = Product.objects.create(name="Сок", volume=D("1"))
    shipment = ProductShipment.objects.create(date=DAY[26], customer=Company.objects.create(name="Магазин", inn="1"))
    shipment.assign_number()
    shipment.lines.create(product=tea, quantity=300, amount=D(1))
    shipment.rebuild_moves()
    return {"tea": tea, "juice": juice}


def post(client, data, date="2026-10-25"):
    return client.post(reverse("production:product_opening"), {"date": date, **data})


def test_the_opening_is_dated_before_the_first_movement(client, technologist, goods):
    client.force_login(technologist)
    form = client.get(reverse("production:product_opening")).context["form"]
    assert form.initial["date"] == DAY[25]
    assert form.books[goods["tea"].pk] == -300


def test_todays_count_works_the_opening_out(client, technologist, goods):
    client.force_login(technologist)
    tea = goods["tea"]
    assert post(client, {f"counted_{tea.pk}": "1200"}).status_code == 302  # on the shelf today: 1200
    opening = ProductMove.objects.get(product=tea, kind=ProductMove.Kind.OPENING)
    assert (opening.date, opening.quantity) == (DAY[25], 1500)  # 1200 + the 300 shipped since
    assert product_stock()[tea.pk] == 1200


def test_typed_directly_saved_again_and_removed(client, technologist, goods):
    client.force_login(technologist)
    tea, juice = goods["tea"], goods["juice"]
    post(client, {f"opening_{tea.pk}": "1000", f"opening_{juice.pk}": "50"})
    assert product_stock()[tea.pk] == 700 and product_stock()[juice.pk] == 50
    post(client, {f"opening_{tea.pk}": "900", f"opening_{juice.pk}": "0"}, date="2026-10-20")
    assert ProductMove.objects.filter(kind=ProductMove.Kind.OPENING).count() == 1  # juice's removed
    opening = ProductMove.objects.get(product=tea, kind=ProductMove.Kind.OPENING)
    assert (opening.date, opening.quantity) == (DAY[20], 900)
    # The page shows what was saved, and books without it.
    form = client.get(reverse("production:product_opening")).context["form"]
    assert form.initial[f"opening_{tea.pk}"] == 900 and form.books[tea.pk] == -300


def test_a_count_below_the_books_is_refused(client, technologist, goods):
    client.force_login(technologist)
    juice = goods["juice"]
    services.set_product_openings(DAY[25], {juice: 100})
    ProductMove.objects.create(product=juice, date=DAY[27], kind=ProductMove.Kind.OUTPUT, quantity=50)
    response = post(client, {f"counted_{juice.pk}": "30"})  # the books already say 50 without the opening
    assert f"counted_{juice.pk}" in response.context["form"].errors


def test_only_those_who_change_finished_goods_save_it(client, finance, goods):
    client.force_login(finance)  # views finished goods only
    assert client.get(reverse("production:product_opening")).status_code == 200
    assert post(client, {f"opening_{goods['tea'].pk}": "10"}).status_code == 403
