"""Production: daily output, stock by recipes, stock pages and movements."""

import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from finance_saber.cashbook.models import Company
from finance_saber.production import services
from finance_saber.production.models import (
    Material,
    MaterialMove,
    Product,
    ProductionRun,
    ProductMove,
    RecipeLine,
    material_stock,
    product_stock,
)

D = Decimal
DAY = datetime.date(2026, 10, 22)


@pytest.fixture
def sugar(db):
    material = Material.objects.create(name="Сахар", unit="кг")
    MaterialMove.objects.create(material=material, date=DAY, kind=MaterialMove.Kind.OPENING, quantity=D("100"))
    return material


@pytest.fixture
def cans(db):
    material = Material.objects.create(name="Банка", unit="шт", kind=Material.Kind.PACKAGING)
    MaterialMove.objects.create(material=material, date=DAY, kind=MaterialMove.Kind.OPENING, quantity=D("1000"))
    return material


@pytest.fixture
def drink(sugar, cans):
    product = Product.objects.create(name="Green Tea 0,450 л", volume=D("0.45"))
    RecipeLine.objects.create(product=product, material=sugar, quantity_per_unit=D("0.0355"))
    RecipeLine.objects.create(product=product, material=cans, quantity_per_unit=D("1"))
    return product


# --- Recording a day ------------------------------------------------------------------


def test_saving_a_day_adds_goods_and_writes_off_materials(drink, sugar, cans, user):
    services.save_day(DAY, {drink: 600}, user=user)
    assert product_stock() == {drink.pk: D("600")}
    assert material_stock() == {sugar.pk: D("100") - D("21.3"), cans.pk: D("400")}


def test_a_draft_is_re_saved_until_it_is_posted(drink, sugar, cans):
    services.save_day(DAY, {drink: 600}, post=False)
    services.save_day(DAY, {drink: 100})
    assert ProductionRun.objects.get().quantity == 100
    assert product_stock()[drink.pk] == D("100")
    assert material_stock()[cans.pk] == D("900")


def test_a_posted_day_is_not_changed_from_the_day_page(drink, cans):
    """Produced: a posted batch changes only through its correction (with the right and a reason)."""
    services.save_day(DAY, {drink: 600})
    assert services.save_day(DAY, {drink: 100}) == 0
    assert services.save_day(DAY, {drink: 0}) == 0
    run = ProductionRun.objects.get()
    assert (run.is_posted, run.quantity) == (True, 600)
    assert material_stock()[cans.pk] == D("400")


def test_unchanged_day_changes_nothing(drink):
    services.save_day(DAY, {drink: 600})
    assert services.save_day(DAY, {drink: 600}) == 0


def test_later_recipe_change_does_not_rewrite_saved_days(drink, sugar):
    services.save_day(DAY, {drink: 100})
    RecipeLine.objects.filter(material=sugar).update(quantity_per_unit=D("1"))
    assert material_stock()[sugar.pk] == D("96.45")


def test_history_runs_do_not_move_stock(drink, cans):
    run = ProductionRun.objects.create(date=DAY, product=drink, quantity=500, affects_stock=False)
    run.rebuild_moves()
    assert product_stock() == {}
    assert material_stock()[cans.pk] == D("1000")


def test_material_needs_warn_about_shortage(drink, cans):
    [needs_cans] = [need for need in services.material_needs({drink: 1500}) if need.material == cans]
    assert needs_cans.needed == D("1500")
    assert needs_cans.stock_after == D("-500")
    assert needs_cans.is_short


def test_material_needs_for_a_saved_day_add_its_own_use_back(drink, cans):
    services.save_day(DAY, {drink: 600})
    [needs_cans] = [need for need in services.material_needs({drink: 600}, date=DAY) if need.material == cans]
    assert needs_cans.stock_after == D("400")


def test_units_possible_is_limited_by_the_scarcest_material(drink):
    # Sugar allows 100 / 0.0355 = 2816, cans 1000.
    assert services.units_possible([drink]) == {drink.pk: 1000}


def test_stock_count_books_the_difference(sugar, user):
    move = services.count_stock(sugar, D("90"), DAY, user=user)
    assert (move.kind, move.quantity, move.counted) == (MaterialMove.Kind.ADJUSTMENT, D("-10"), D("90"))
    assert material_stock()[sugar.pk] == D("90")


# --- Pages ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url_name", ["daily", "journal", "materials", "products", "recipes", "moves", "material_receipt", "shipment"]
)
def test_pages_render(client, user, drink, url_name):
    client.force_login(user)
    assert client.get(reverse(f"production:{url_name}")).status_code == 200


def test_daily_page_saves_when_nothing_runs_short(client, user, drink):
    client.force_login(user)
    url = f"{reverse('production:daily')}?date={DAY.isoformat()}"
    response = client.post(url, {f"product_{drink.pk}": "600"})
    assert response.status_code == 302
    assert ProductionRun.objects.get().quantity == 600


def test_daily_page_asks_before_going_below_zero(client, user, drink):
    client.force_login(user)
    url = f"{reverse('production:daily')}?date={DAY.isoformat()}"
    response = client.post(url, {f"product_{drink.pk}": "1500"})
    assert response.status_code == 200
    assert response.context["shortage"]
    assert not ProductionRun.objects.exists()

    response = client.post(url, {f"product_{drink.pk}": "1500", "confirm": "1"})
    assert response.status_code == 302
    assert ProductionRun.objects.get().quantity == 1500


def test_journal_shows_the_month_grid(client, user, drink):
    services.save_day(DAY, {drink: 600})
    client.force_login(user)
    response = client.get(reverse("production:journal"), {"month": "2026-10"})
    [row] = response.context["rows"]
    assert row["cells"][21] == 600
    assert row["total"] == 600
    assert response.context["grand_total"] == 600


def test_write_off_has_a_reason_and_no_supplier(client, user, sugar):
    client.force_login(user)
    page = client.get(reverse("production:material_write_off")).content.decode()
    assert 'name="supplier"' not in page
    client.post(
        reverse("production:material_write_off"),
        {"date": DAY.isoformat(), "material": sugar.pk, "quantity": "5", "note": "брак"},
    )
    assert MaterialMove.objects.latest("pk").note == "брак"


def test_shipment_takes_goods_out(client, user, drink):
    services.save_day(DAY, {drink: 600})
    customer = Company.objects.create(name="ООО Магазин", inn="770000009")
    client.force_login(user)
    client.post(
        reverse("production:shipment"),
        {
            "customer": customer.pk, "number": "", "date": DAY.isoformat(), "note": "",
            "lines-TOTAL_FORMS": "1", "lines-INITIAL_FORMS": "0", "lines-MIN_NUM_FORMS": "1",
            "lines-MAX_NUM_FORMS": "1000", "lines-0-product": drink.pk, "lines-0-quantity": "240",
        },
    )  # fmt: skip
    assert product_stock()[drink.pk] == D("360")
    assert ProductMove.objects.filter(kind=ProductMove.Kind.SHIPMENT).get().quantity == D("-240")


def test_stock_count_page(client, user, sugar):
    client.force_login(user)
    response = client.post(
        reverse("production:stock_count", args=["material"]),
        {"date": DAY.isoformat(), "item": sugar.pk, "counted": "95"},
    )
    assert response.status_code == 302
    assert material_stock()[sugar.pk] == D("95")


def test_manual_movement_can_be_cancelled_and_restored(client, user, sugar):
    client.force_login(user)
    move = MaterialMove.objects.get()
    url = reverse("production:move_cancel", args=["materials", move.pk])
    client.post(url)
    assert material_stock().get(sugar.pk, 0) == 0
    client.post(url)
    assert material_stock()[sugar.pk] == D("100")


def test_production_movements_cannot_be_cancelled_by_hand(client, user, drink):
    services.save_day(DAY, {drink: 10})
    client.force_login(user)
    move = ProductMove.objects.get()
    assert client.post(reverse("production:move_cancel", args=["products", move.pk])).status_code == 404


def test_recipe_page_saves_norms(client, user, drink, sugar, cans):
    client.force_login(user)
    lines = list(drink.recipe.order_by("id"))
    data = {
        "name": drink.name,
        "sales_name": "",
        "volume": "0.45",
        "position": "0",
        "is_active": "on",
        "recipe-TOTAL_FORMS": "2",
        "recipe-INITIAL_FORMS": "2",
        "recipe-MIN_NUM_FORMS": "1",
        "recipe-MAX_NUM_FORMS": "1000",
    }
    for index, line in enumerate(lines):
        data |= {
            f"recipe-{index}-id": line.pk,
            f"recipe-{index}-product": drink.pk,
            f"recipe-{index}-material": line.material_id,
            f"recipe-{index}-quantity_per_unit": "0,04" if line.material == sugar else "1",
            f"recipe-{index}-position": "0",
        }
    response = client.post(reverse("production:recipe_edit", args=[drink.pk]), data)
    assert response.status_code == 302
    assert drink.recipe.get(material=sugar).quantity_per_unit == D("0.04")


def test_movements_say_why_and_keep_a_balance_and_download(client, user, drink, sugar):
    """Each movement says why (the product a material went into, a count's note); with one material, the balance
    after each; «Excel» has every filtered movement and what each product used."""
    import io

    import openpyxl

    services.save_day(DAY, {drink: 600}, user=user)  # uses 21.3 kg of sugar
    MaterialMove.objects.create(material=sugar, date=DAY + datetime.timedelta(days=1),
                                kind=MaterialMove.Kind.WRITE_OFF, quantity=D("-5"), note="Порвался мешок")  # fmt: skip
    client.force_login(user)
    url = reverse("production:moves")
    page = client.get(url, {"target": "materials", "item": sugar.pk})
    rows = {move.kind: move for move in page.context["page_obj"]}
    assert drink.name in rows["consumption"].why.text and rows["consumption"].why.url
    assert "Порвался мешок" in rows["write_off"].why.text
    assert rows["opening"].balance_after == D("100")
    assert rows["consumption"].balance_after == D("78.7")
    assert rows["write_off"].balance_after == D("73.7")
    assert page.context["total_in"] == D("100") and page.context["total_out"] == D("26.3")

    download = client.get(url, {"target": "materials", "item": sugar.pk, "export": "xlsx"})
    book = openpyxl.load_workbook(io.BytesIO(download.content))
    moves, used = book.worksheets
    assert moves.max_row == 1 + 3  # the header, the opening, the consumption, the write-off
    assert [row for row in used.iter_rows(min_row=2, values_only=True)][0][3:] == (drink.name, 21.3)


def test_the_materials_page_names_those_below_zero(client, user, sugar, cans):
    """Even one hidden from the list — inactive, or not matching the search — is named, with its movements."""
    MaterialMove.objects.create(material=sugar, date=DAY, kind=MaterialMove.Kind.CONSUMPTION, quantity=D("-130"))
    Material.objects.filter(pk=sugar.pk).update(is_active=False)
    client.force_login(user)
    response = client.get(reverse("production:materials"), {"q": "Банка"})
    assert [(material, amount) for material, amount in response.context["short"]] == [(sugar, D("-30"))]
    assert response.context["short_count"] == 1
    assert f"item={sugar.pk}" in response.content.decode()
