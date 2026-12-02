"""Correcting what a produced batch used: only that batch and its stock change, for those given the right."""

import datetime
from decimal import Decimal

import pytest
from django.urls import reverse

from finance_saber.audit.models import AuditEvent
from finance_saber.production import services
from finance_saber.production.models import ClosedPeriod, Material, MaterialMove, Product, RecipeLine
from finance_saber.users.roles import change_access

D = Decimal
DAY = datetime.date(2026, 11, 10)


@pytest.fixture
def batch(db):
    """Tea, 1000 units with sugar 0,1 kg each (100 kg) and lemon 0,01 (10 kg); the recipe says the same."""
    sugar = Material.objects.create(name="Сахар", unit="кг")
    lemon = Material.objects.create(name="Лимон", unit="кг")
    honey = Material.objects.create(name="Мёд", unit="кг")
    tea = Product.objects.create(name="Чай", volume=D("0.45"))
    for material in (sugar, lemon, honey):
        MaterialMove.objects.create(material=material, date=DAY, kind=MaterialMove.Kind.OPENING, quantity=1000)
    lines = [services.CalculationLine(sugar, D("0.1")), services.CalculationLine(lemon, D("0.01"), defect=D(1))]
    run, _ = services.save_calculation(DAY, tea, 1000, None, lines)
    return {"run": run, "sugar": sugar, "lemon": lemon, "honey": honey, "tea": tea}


def data(run, rows, extra=(), reason="выпущено по старой рецептуре", **batch):
    """rows: {line: written off or None (removed)}; extra: [(material, written off)]; batch: quantity, cancel…"""
    post = {
        "quantity": run.quantity, "batch_quantity": run.batch_quantity or "", **batch, "reason": reason,
        "lines-TOTAL_FORMS": str(len(rows) + len(extra)), "lines-INITIAL_FORMS": str(len(rows)),
        "lines-MIN_NUM_FORMS": "0", "lines-MAX_NUM_FORMS": "1000",
    }  # fmt: skip
    for index, (line, value) in enumerate(rows.items()):
        post[f"lines-{index}-id"] = line.pk
        post[f"lines-{index}-run"] = run.pk
        post[f"lines-{index}-written_off"] = "" if value is None else value
        if value is None:
            post[f"lines-{index}-DELETE"] = "on"
    for index, (material, value) in enumerate(extra, start=len(rows)):
        post |= {
            f"lines-{index}-material": material.pk,
            f"lines-{index}-written_off": value,
            f"lines-{index}-run": run.pk,
        }
    return post


@pytest.fixture
def corrector(technologist):
    """A technologist whose role was given «Correcting a produced batch's materials» under Roles and permissions."""
    change_access(technologist.groups.first().name, {"batch_correction": "edit"})
    return type(technologist).objects.get(pk=technologist.pk)  # fresh: permissions are cached per object


def test_only_those_given_the_right_may_correct(client, technologist, user, batch):
    url = reverse("production:batch_correct", args=[batch["run"].pk])
    for person in (technologist, user):  # not standard for any role, the director included
        client.force_login(person)
        assert client.get(url).status_code == 403
        assert (
            "Исправить расход" not in client.get(reverse("production:batch", args=[batch["run"].pk])).content.decode()
        )


def test_correcting_changes_this_batch_and_its_stock_only(client, corrector, batch):
    run, sugar, lemon, honey = batch["run"], batch["sugar"], batch["lemon"], batch["honey"]
    sugar_line, lemon_line = run.lines.get(material=sugar), run.lines.get(material=lemon)
    client.force_login(corrector)
    url = reverse("production:batch_correct", args=[run.pk])
    response = client.post(url, data(run, {sugar_line: "120", lemon_line: None}, extra=[(honey, "5")]))
    assert response.status_code == 302
    lines = {line.material: line for line in run.lines.all()}
    assert set(lines) == {sugar, honey}
    assert (lines[sugar].quantity_per_unit, lines[sugar].used, lines[sugar].consumed) == (D("0.1"), 120, 120)
    assert (lines[honey].quantity_per_unit, lines[honey].consumed) == (0, 5)
    moves = {move.material: move.quantity for move in MaterialMove.objects.filter(run=run)}
    assert moves == {sugar: -120, honey: -5}  # the lemon went back to stock
    # The recipe stays as it was.
    assert {line.material: line.quantity_per_unit for line in RecipeLine.objects.filter(product=batch["tea"])} == {
        sugar: D("0.1"), lemon: D("0.01"),
    }  # fmt: skip
    run.refresh_from_db()
    assert "выпущено по старой рецептуре" in run.note
    assert AuditEvent.objects.filter(model="production.runline", action=AuditEvent.Action.DELETE).exists()


def test_a_correction_is_checked(client, corrector, batch):
    run, sugar, lemon = batch["run"], batch["sugar"], batch["lemon"]
    sugar_line, lemon_line = run.lines.get(material=sugar), run.lines.get(material=lemon)
    client.force_login(corrector)
    url = reverse("production:batch_correct", args=[run.pk])
    below_defect = client.post(url, data(run, {sugar_line: "100", lemon_line: "0,5"}))
    assert "written_off" in below_defect.context["lines"].forms[1].errors  # the lemon's defect is 1
    twice = client.post(url, data(run, {sugar_line: "100", lemon_line: "10"}, extra=[(sugar, "3")]))
    assert "material" in twice.context["lines"].forms[2].errors
    none_left = client.post(url, data(run, {sugar_line: None, lemon_line: None}))
    assert none_left.context["lines"].non_form_errors()
    no_reason = client.post(url, data(run, {sugar_line: "90", lemon_line: "10"}, reason=""))
    assert "reason" in no_reason.context["form"].errors
    assert run.lines.get(material=sugar).used is None  # nothing was saved


def test_a_closed_period_stays_closed(client, corrector, batch):
    run, sugar, lemon = batch["run"], batch["sugar"], batch["lemon"]
    ClosedPeriod.objects.create(closed_until=datetime.date(2026, 11, 30))
    client.force_login(corrector)
    post = data(run, {run.lines.get(material=sugar): "120", run.lines.get(material=lemon): "10"})
    response = client.post(reverse("production:batch_correct", args=[run.pk]), post, follow=True)
    assert "закрыт" in response.content.decode()
    assert run.lines.get(material=sugar).used is None


def test_units_and_brewed_are_corrected_too(client, corrector, batch):
    run, sugar, lemon = batch["run"], batch["sugar"], batch["lemon"]
    client.force_login(corrector)
    rows = {run.lines.get(material=sugar): "100", run.lines.get(material=lemon): "11"}
    client.post(reverse("production:batch_correct", args=[run.pk]), data(run, rows, quantity=900, batch_quantity=1000))
    run.refresh_from_db()
    assert (run.quantity, run.batch_quantity) == (900, 1000)
    assert MaterialMove.objects.get(run=run, kind=MaterialMove.Kind.CONSUMPTION, material=sugar).quantity == -100
    from finance_saber.production.models import ProductMove

    assert ProductMove.objects.get(run=run).quantity == 900


def test_a_batch_that_wasnt_produced_is_cancelled_with_a_reason(client, corrector, batch):
    run, sugar, lemon = batch["run"], batch["sugar"], batch["lemon"]
    client.force_login(corrector)
    rows = {run.lines.get(material=sugar): "100", run.lines.get(material=lemon): "11"}
    post = data(run, rows, cancel="on", reason="ошибочно введено")
    assert client.post(reverse("production:batch_correct", args=[run.pk]), post).status_code == 302
    run.refresh_from_db()
    assert run.is_cancelled and "ошибочно введено" in run.note
    assert not MaterialMove.objects.filter(run=run).exists()  # its materials are back in stock


def test_the_batch_page_has_no_calculation_button(client, corrector, batch):
    client.force_login(corrector)
    content = client.get(reverse("production:batch", args=[batch["run"].pk])).content.decode()
    assert "Исправить расход" in content
    assert (
        reverse("production:calculation", kwargs={"date": DAY.isoformat(), "product_pk": batch["tea"].pk})
        not in content
    )


def test_a_closed_batch_is_said_to_be_closed_up_front(client, corrector, batch):
    ClosedPeriod.objects.create(closed_until=datetime.date(2026, 11, 30))
    client.force_login(corrector)
    page = client.get(reverse("production:batch_correct", args=[batch["run"].pk]))
    assert page.context["closed"] and "Сохранить исправление" not in page.content.decode()


def test_only_the_lines_really_changed_are_marked_as_edited(client, corrector, batch):
    run, sugar, lemon = batch["run"], batch["sugar"], batch["lemon"]
    client.force_login(corrector)
    rows = {run.lines.get(material=sugar): "120", run.lines.get(material=lemon): "11"}  # lemon: norm 10 + defect 1
    client.post(reverse("production:batch_correct", args=[run.pk]), data(run, rows))
    assert run.lines.get(material=sugar).used == 120
    assert run.lines.get(material=lemon).used is None  # unchanged: still "by the norm"


def test_the_stock_figures_open_their_movements(client, finance, batch, monkeypatch):
    from django.utils import timezone

    monkeypatch.setattr(timezone, "localdate", lambda *args: DAY)  # «this month» is the batch's month, not today's
    client.force_login(finance)
    content = client.get(reverse("production:materials")).content.decode()
    sugar = batch["sugar"]
    # «Расход за месяц» opens this month's production use; «Остаток» opens every movement.
    assert f"?target=materials&item={sugar.pk}&kind=consumption&from=" in content
    assert f'?target=materials&item={sugar.pk}"' in content
