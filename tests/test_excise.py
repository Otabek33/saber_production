"""Excise on sales (production/excise.py): units sold × litres × the group's rate per litre, in USD at the month's rate;
the «Дт-Кт» excise account takes it as its «Прочие» credit; the handbook and the month's page."""

import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.urls import reverse

from finance_saber.core.memo import request_memo
from finance_saber.production import excise
from finance_saber.production.models import ExciseGroup, ExciseRate, Product
from finance_saber.reporting import sales
from finance_saber.settlements import dtkt
from finance_saber.settlements.models import DtKtEntry, DtKtRow, EntryKind, Section

D = Decimal
OCT = datetime.date(2026, 10, 1)


@pytest.fixture
def goods(db, monkeypatch):
    """Two drinks with excise and water without; October sold 1 000 juice (100 of them export), 200 energy, 50 water."""
    sweet = ExciseGroup.objects.create(name="Sweet", position=1)
    energy = ExciseGroup.objects.create(name="Energy", position=2)
    ExciseRate.objects.create(group=sweet, date=datetime.date(2026, 1, 1), per_liter=D(500))
    ExciseRate.objects.create(group=sweet, date=datetime.date(2026, 10, 15), per_liter=D(535))  # kept as October's
    ExciseRate.objects.create(group=sweet, date=datetime.date(2026, 11, 1), per_liter=D(600))  # not yet
    ExciseRate.objects.create(group=energy, date=datetime.date(2026, 1, 1), per_liter=D(2150))
    juice = Product.objects.create(name="Juice 0,45", volume=D("0.45"), excise_group=sweet)
    power = Product.objects.create(name="Energy 0,25", volume=D("0.25"), excise_group=energy)
    water = Product.objects.create(name="Water 0,33", volume=D("0.33"))

    def report(month, *args, **kwargs):
        def item(product, units, export=0):
            return SimpleNamespace(product=product, figures=SimpleNamespace(units=units, export_units=export))

        return SimpleNamespace(rate=D(12000), products=[item(juice, 1000, 100), item(power, 200), item(water, 50)])

    monkeypatch.setattr(sales, "build", report)
    return SimpleNamespace(sweet=sweet, energy=energy, juice=juice, power=power, water=water)


def test_the_months_excise(goods):
    """900 juice × 0.45 l × 535 + 200 energy × 0.25 l × 2 150, at 12 000 a dollar; water bears none."""
    month = excise.build(OCT)
    juice, power = month.lines
    assert juice.taxed == 900 and juice.per_liter == D(535) and juice.uzs == D(216675)
    assert round(juice.per_unit, 5) == D("0.02006")  # 535 × 0.45 / 12 000, as «Зона сборки»
    assert power.uzs == D(107500)
    assert month.uzs == D(324175) and month.usd == D(324175) / 12000
    assert [line.product for line in month.untaxed] == [goods.water] and month.unrated == []
    assert excise.build(datetime.date(2026, 11, 1)).lines[0].per_liter == D(600)  # the new rate from its month


def test_a_group_without_a_rate_is_listed(goods):
    goods.energy.rates.all().delete()
    month = excise.build(OCT)
    assert [line.product for line in month.unrated] == [goods.power]
    assert month.uzs == D(216675)


def test_the_excise_row_is_credited_with_it(goods):
    """The excise account's «Прочие» credit is the month's excise: the workbook's figure gives way, a typed one
    stays."""
    row = DtKtRow.objects.create(section=Section.OTHER, name="Акциз", collects_excise=True, opening_month=OCT)
    DtKtEntry.objects.create(row=row, month=OCT, kind=EntryKind.OTHER, credit=D(99), from_workbook=True)
    with request_memo():
        line = next(line for line in dtkt.build(OCT).lines if line.row == row)
    due = excise.total(OCT)
    assert line.credit[EntryKind.OTHER] == due and line.excise == due and line.workbook_excise == D(99)
    DtKtEntry.objects.filter(row=row).update(from_workbook=False)
    with request_memo():
        line = next(line for line in dtkt.build(OCT).lines if line.row == row)
    assert line.credit[EntryKind.OTHER] == D(99) and line.excise is None


def test_the_pages(client, finance, technologist, goods):
    client.force_login(technologist)
    assert client.get(reverse("production:excise_rates")).status_code == 403
    client.force_login(finance)
    page = client.get(reverse("production:excise_month"), {"month": "2026-10"})
    assert page.status_code == 200 and page.context["report"].uzs == D(324175)
    url = reverse("production:excise_rates")
    assert client.get(url).status_code == 200
    saved = client.post(url, {"action": "rate", "rate-group": goods.energy.pk, "rate-date": "2026-12",
                              "rate-per_liter": "2 300", "rate-note": ""})  # fmt: skip
    assert saved.status_code == 302
    assert goods.energy.rates.get(date=datetime.date(2026, 12, 1)).per_liter == D(2300)
    client.post(url, {"action": "assign", f"product-{goods.water.pk}": goods.sweet.pk})
    goods.water.refresh_from_db()
    assert goods.water.excise_group == goods.sweet


def test_a_closed_month_keeps_its_rates_and_groups(client, finance, goods, monkeypatch):
    """A rate dated in a closed month is refused, and so is a new group for a product sold in it."""
    from finance_saber.production import excise_views, periods

    monkeypatch.setattr(periods, "closed_until", lambda: datetime.date(2026, 10, 31))
    monkeypatch.setattr(excise_views, "_closed_sales", lambda product: True)
    client.force_login(finance)
    url = reverse("production:excise_rates")
    page = client.post(url, {"action": "rate", "rate-group": goods.energy.pk, "rate-date": "2026-10",
                             "rate-per_liter": "1", "rate-note": ""})  # fmt: skip
    assert page.status_code == 200 and not goods.energy.rates.filter(per_liter=1).exists()
    client.post(url, {"action": "assign", f"product-{goods.juice.pk}": ""})
    goods.juice.refresh_from_db()
    assert goods.juice.excise_group == goods.sweet
