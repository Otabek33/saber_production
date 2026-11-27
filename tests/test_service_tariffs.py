"""Service tariffs: a batch names who bottled it; its bottling costs that contractor's price per unit, and the
contractor is owed it in «Дт-Кт» (services without VAT, VAT offset)."""

import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from finance_saber.cashbook.models import Company, ExchangeRate
from finance_saber.production import costing, services
from finance_saber.production.models import Material, MaterialReceipt, Product, ProductionRun, RecipeLine, ServiceTariff
from finance_saber.production.tariffs import Tariffs, bills, last_contractors
from finance_saber.reporting import stock_zone
from finance_saber.reporting.expenses import Rates
from finance_saber.settlements import dtkt
from finance_saber.settlements.models import DtKtRow, EntryKind, Section

D = Decimal
OCT = datetime.date(2026, 10, 1)


def day(number):
    return datetime.date(2026, 10, number)


@pytest.fixture
def bottling(db):
    """Bottling, 1 per can; «ООО Розлив» charges 672 UZS a can with 12% VAT from October (600 without), and 784 from
    the 20th; «ООО Другой» has no tariff. The dollar is 12 000."""
    ExchangeRate.objects.create(date=OCT, rate=D(12000))
    service = Material.objects.create(name="Т Услуга Розлив", unit="шт", kind=Material.Kind.SERVICE)
    drink = Product.objects.create(name="Т Чай", volume=D("0.45"))
    RecipeLine.objects.create(product=drink, material=service, quantity_per_unit=D(1))
    bottler = Company.objects.create(name="ООО Розлив", inn="31", report_code=D(301))
    other = Company.objects.create(name="ООО Другой", inn="32")
    ServiceTariff.objects.create(service=service, contractor=bottler, price=D(672), valid_from=OCT)
    ServiceTariff.objects.create(service=service, contractor=bottler, price=D(784), valid_from=day(20))
    return {"service": service, "drink": drink, "bottler": bottler, "other": other}


def test_the_tariff_of_a_day_is_the_latest_from_on_or_before_it(bottling):
    tariffs = Tariffs()
    service, bottler = bottling["service"], bottling["bottler"]
    assert tariffs.on(service.pk, bottler.pk, datetime.date(2026, 9, 30)) is None
    assert tariffs.on(service.pk, bottler.pk, day(19)).net == D(600)
    assert tariffs.on(service.pk, bottler.pk, day(20)).net == D(700)
    assert tariffs.on(service.pk, bottling["other"].pk, day(19)) is None
    assert tariffs.on(service.pk, None, day(19)) is None
    assert tariffs.contractors() == {bottler.pk}


def test_the_daily_page_saves_who_bottled_and_offers_it_next_time(client, user, bottling):
    drink, bottler = bottling["drink"], bottling["bottler"]
    client.force_login(user)
    url = reverse("production:daily") + "?date=2026-10-05"
    page = client.get(url)
    assert f"contractor_{drink.pk}" in page.context["form"].fields
    client.post(url, {f"product_{drink.pk}": 1000, f"contractor_{drink.pk}": bottler.pk, "confirm": "1"})
    run = ProductionRun.objects.get(product=drink, date=day(5))
    assert run.contractor == bottler and run.is_posted
    assert last_contractors() == {drink.pk: bottler.pk}


def test_a_batch_takes_its_bottling_at_the_contractors_tariff_without_vat(bottling):
    drink, bottler = bottling["drink"], bottling["bottler"]
    services.save_day(day(5), {drink: 1000}, contractors={drink: bottler})
    services.save_day(day(21), {drink: 500}, contractors={drink: bottler})
    first, second = ProductionRun.objects.filter(product=drink).order_by("date")
    costs = costing.batch_costs([first, second])
    assert costs[first.pk].amount == D(600_000)  # 1 000 cans at 600
    assert costs[second.pk].amount == D(350_000)  # 500 at 700: the new price from the 20th


def test_without_a_tariff_the_service_keeps_its_months_acts(bottling):
    drink, other, service = bottling["drink"], bottling["other"], bottling["service"]
    receipt = MaterialReceipt.objects.create(supplier=other, number="S-1", date=day(30))
    receipt.lines.create(material=service, quantity=D(1000), amount=D(500_000), vat_rate=0)
    receipt.rebuild_moves()
    services.save_day(day(5), {drink: 1000}, contractors={drink: other})
    run = ProductionRun.objects.get(product=drink)
    assert costing.batch_costs([run])[run.pk].amount == D(500_000)


def test_the_stock_report_takes_the_service_in_and_out_at_the_tariff(bottling):
    drink, bottler, service = bottling["drink"], bottling["bottler"], bottling["service"]
    services.save_day(day(5), {drink: 1200}, contractors={drink: bottler})
    zone = stock_zone.build(OCT, targets=(stock_zone.MATERIALS,))
    line = next(line for line in zone.materials.lines if line.item == service)
    assert line.income.quantity == line.outgo.quantity == D(1200)
    assert line.income.usd == line.outgo.usd == D(60)  # 1 200 × 600 UZS ÷ 12 000
    assert line.closing.quantity == 0 and line.closing.usd == 0


def test_the_contractor_is_credited_its_services_and_the_vat(bottling):
    drink, bottler, service = bottling["drink"], bottling["bottler"], bottling["service"]
    services.save_day(day(5), {drink: 1000}, contractors={drink: bottler})
    services.save_day(day(6), {drink: 400}, contractors={drink: bottling["other"]})  # no tariff: owes nothing
    assert bills(OCT, day(31), Rates())[bottler.pk].net == D(50)  # 600 000 UZS
    # Its act entered as a receipt anyway: the service line doesn't count twice, a material line still does.
    sugar = Material.objects.create(name="Т Сахар", unit="кг")
    receipt = MaterialReceipt.objects.create(supplier=bottler, number="A-1", date=day(30))
    receipt.lines.create(material=service, quantity=D(1000), amount=D(672_000), vat_rate=D(12))
    receipt.lines.create(material=sugar, quantity=D(10), amount=D(120_000), vat_rate=0)
    row = DtKtRow.objects.create(section=Section.LOCAL, name="ООО Розлив", company_code=D(301), opening_month=OCT)
    line = next(line for line in dtkt.build(OCT).lines if line.row == row)
    assert line.credit[EntryKind.SERVICES] == D(50)
    assert line.credit[EntryKind.VAT] == D(6)  # 72 000 UZS
    assert line.credit[EntryKind.WAREHOUSE] == D(10)  # the sugar alone
    assert line.bottling == {EntryKind.SERVICES: D(50), EntryKind.VAT: D(6)}
    texts = [document.text for document in dtkt.documents_of(dtkt.row_key(row), OCT)]
    assert any(text.startswith("Bottling") or text.startswith("Розлив") for text in texts)


def test_finance_keeps_the_tariffs_the_technologist_only_sees_them(client, finance, technologist, bottling):
    url = reverse("production:service_tariffs")
    client.force_login(technologist)
    assert client.get(url).status_code == 200
    assert client.post(url, {}).status_code == 403
    client.force_login(finance)
    page = client.get(url)
    assert page.status_code == 200 and "ООО Розлив" in page.content.decode()
    data = {"contractor": bottling["other"].pk, "service": bottling["service"].pk, "price": "560", "currency": "UZS",
            "vat_rate": "12", "valid_from": "2026-10-01", "note": ""}  # fmt: skip
    assert client.post(url, data).status_code == 302
    assert ServiceTariff.objects.filter(contractor=bottling["other"]).count() == 1
    assert client.post(url, data).status_code == 200  # the same date again: an error, not a second price
    tariff = ServiceTariff.objects.get(contractor=bottling["other"])
    client.post(reverse("production:service_tariff_delete", args=[tariff.pk]))
    assert not ServiceTariff.objects.filter(contractor=bottling["other"]).exists()


# --- The services handbook ----------------------------------------------------------------------------------------


def test_the_services_handbook_puts_a_service_in_the_chosen_products_recipes(client, user, bottling):
    """Marking, ticked for two products at 1 a can, goes into both recipes; unticking one takes it out of that one."""
    tea, service = bottling["drink"], bottling["service"]
    juice = Product.objects.create(name="Т Сок", volume=D("1"))
    client.force_login(user)
    data = {"name": "Т Маркировка", "unit": "шт", "report_code": "", "report_name": "", "is_active": "on",
            "products": [tea.pk, juice.pk], "norm": "1"}  # fmt: skip
    assert client.post(reverse("production:service_add"), data).status_code == 302
    marking = Material.objects.get(name="Т Маркировка")
    assert marking.kind == Material.Kind.SERVICE
    assert set(RecipeLine.objects.filter(material=marking).values_list("product__name", flat=True)) == {
        "Т Чай",
        "Т Сок",
    }
    edit = reverse("production:service_edit", args=[marking.pk])
    assert set(client.get(edit).context["form"].initial["products"]) == {tea.pk, juice.pk}
    client.post(edit, {**data, "products": [juice.pk]})
    assert list(RecipeLine.objects.filter(material=marking).values_list("product__name", flat=True)) == ["Т Сок"]
    page = client.get(reverse("production:services"))
    assert [row[0] for row in page.context["rows"]] == [marking, service]  # by name
    # Opening a service as a material leads to the handbook.
    assert client.get(reverse("production:material_edit", args=[marking.pk])).url == edit


def test_services_are_not_offered_as_raw_materials(client, user, bottling):
    client.force_login(user)
    recipe = client.get(reverse("production:recipe_edit", args=[bottling["drink"].pk]))
    assert bottling["service"] not in recipe.context["formset"].forms[0].fields["material"].queryset
    assert [line.material for line in recipe.context["service_lines"]] == [bottling["service"]]
    receipt = client.get(reverse("production:material_receipt"))
    assert bottling["service"] not in receipt.context["lines"].empty_form.fields["material"].queryset


def test_the_calculation_shows_the_products_services_and_saves_them_with_the_batch(client, user, bottling):
    drink, bottler, service = bottling["drink"], bottling["bottler"], bottling["service"]
    sugar = Material.objects.create(name="Т Сахар", unit="кг")
    RecipeLine.objects.create(product=drink, material=sugar, quantity_per_unit=D("0.01"))
    client.force_login(user)
    url = reverse("production:calculation", args=["2026-10-05", drink.pk])
    page = client.get(url)
    assert [form.initial["material"] for form in page.context["formset"].forms] == [sugar]  # the service apart
    assert [line.material for line in page.context["service_lines"]] == [service]
    assert page.context["service_prices"] == {str(bottler.pk): {str(service.pk): 600.0}}
    data = {"quantity": 1000, "batch_quantity": "", "contractor": bottler.pk, "post": "1",
            "lines-TOTAL_FORMS": 1, "lines-INITIAL_FORMS": 0, "lines-MIN_NUM_FORMS": 1, "lines-MAX_NUM_FORMS": 1000,
            "lines-0-material": sugar.pk, "lines-0-norm": "0.01", "lines-0-allowed_loss": "2"}  # fmt: skip
    assert client.post(url, data).status_code == 302
    run = ProductionRun.objects.get(product=drink)
    assert set(run.lines.values_list("material__name", flat=True)) == {"Т Сахар", "Т Услуга Розлив"}
    assert set(drink.recipe.values_list("material__name", flat=True)) == {"Т Сахар", "Т Услуга Розлив"}
    assert costing.batch_costs([run])[run.pk].amount >= D(600_000)
