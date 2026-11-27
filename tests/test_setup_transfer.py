"""Setup transfer: the setup of one copy (local) goes to another (the server) by name, never by id, and never
deletes what the other copy has."""

import datetime
import json
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

from finance_saber.cashbook.models import Article, Category, Company, CompanyAlias
from finance_saber.core import setup_transfer
from finance_saber.production.models import LandedCost, LandedRule, Material, Product, RecipeLine, ServiceTariff
from finance_saber.reporting.models import ReportLine
from finance_saber.settlements.models import DtKtRow, Section

D = Decimal


@pytest.fixture
def local(db):
    """What was set up here: a report line its category counts in, a firm with its code and an alias, a service in a
    product's recipe at the firm's tariff, a landed rule and a «Дт-Кт» row."""
    line = ReportLine.objects.create(section="partners", group="Поставщики", name="Т Розлив", code=9901, position=5)
    article = Article.objects.create(name="Т Оплата поставщикам", kind="expense")
    Category.objects.create(article=article, name="Т Розлив", report_line=line)
    bottler = Company.objects.create(name="ООО Т Розлив", inn="900000001", report_code=D("301.5"), short_name="Розлив")
    CompanyAlias.objects.create(name="Розлив ООО", company=bottler, source="test")
    service = Material.objects.create(name="Т Услуга Розлив", unit="шт", kind=Material.Kind.SERVICE, report_code="Р1")
    drink = Product.objects.create(name="Т Чай", volume=D("0.45"))
    RecipeLine.objects.create(product=drink, material=service, quantity_per_unit=D(1), allowed_loss=D(0))
    ServiceTariff.objects.create(
        service=service, contractor=bottler, price=D(672), valid_from=datetime.date(2026, 10, 1)
    )
    LandedRule.objects.create(kind=LandedCost.Kind.TRANSPORT_IMPORT, line=line)
    DtKtRow.objects.create(section=Section.LOCAL, name="Т Розлив", company_code=D("301.5"), company=bottler,
                           opening_month=datetime.date(2026, 10, 1), opening=D("-120.5"))  # fmt: skip
    return setup_transfer.export()


def wipe():
    """The server as it was: none of what was set up here."""
    for model in (DtKtRow, LandedRule, ServiceTariff, RecipeLine, CompanyAlias):
        model.objects.all().delete()
    Category.objects.filter(name="Т Розлив").delete()
    Article.objects.filter(name="Т Оплата поставщикам").delete()
    ReportLine.objects.filter(name="Т Розлив").delete()
    Material.objects.filter(name="Т Услуга Розлив").delete()
    Company.objects.filter(inn="900000001").delete()


def test_a_server_with_other_ids_gets_the_setup_by_name(local):
    package = json.loads(setup_transfer.dumps(local))  # as it travels: a file
    wipe()
    # The server has its own records first, so every id differs; the product exists there with its own recipe.
    for name in ("Другая строка", "Ещё одна"):
        ReportLine.objects.create(section="other", name=name)
    sugar = Material.objects.create(name="Т Сахар", unit="кг")
    RecipeLine.objects.create(product=Product.objects.get(name="Т Чай"), material=sugar, quantity_per_unit=D("0.01"))
    report = setup_transfer.load(package)
    assert not report.problems
    bottler = Company.objects.get(inn="900000001")
    assert bottler.report_code == D("301.5") and bottler.short_name == "Розлив"
    line = ReportLine.objects.get(section="partners", name="Т Розлив")
    assert Category.objects.get(name="Т Розлив").report_line == line
    assert CompanyAlias.objects.get(name="Розлив ООО").company == bottler
    row = DtKtRow.objects.get(name="Т Розлив")
    assert row.company == bottler and row.opening == D("-120.5")
    assert LandedRule.objects.filter(kind=LandedCost.Kind.TRANSPORT_IMPORT, line=line).exists()
    assert ServiceTariff.objects.get().contractor == bottler
    recipe = set(Product.objects.get(name="Т Чай").recipe.values_list("material__name", flat=True))
    assert recipe == {"Т Сахар", "Т Услуга Розлив"}  # the server's own line stays
    assert ReportLine.objects.filter(name__in=["Другая строка", "Ещё одна"]).count() == 2  # nothing deleted
    again = setup_transfer.load(package)
    assert setup_transfer.summary(again)["created"] == 0 and setup_transfer.summary(again)["updated"] == 0


def test_a_dry_run_saves_nothing_and_a_missing_reference_is_skipped_not_guessed(local):
    package = json.loads(setup_transfer.dumps(local))
    wipe()
    package["sections"]["companies"] = []  # the firm isn't in the package, nor here
    report = setup_transfer.load(package, dry_run=True)
    assert report.tallies["report_lines"].created == 1 and not ReportLine.objects.filter(name="Т Розлив").exists()
    assert any("company not found" in what for _section, _name, what in report.problems)


def test_the_commands_and_the_page(client, superuser, finance, local, tmp_path):
    path = tmp_path / "setup.json"
    call_command("export_setup", str(path))
    assert json.loads(path.read_text(encoding="utf-8"))["format"] == "finance_saber.setup"
    call_command("load_setup", str(path), "--dry-run")
    url = reverse("core:setup_transfer")
    client.force_login(finance)
    assert client.get(url).status_code == 403
    client.force_login(superuser)
    assert client.get(url + "?download=1")["Content-Disposition"].endswith('setup.json"')
    upload = SimpleUploadedFile("setup.json", path.read_bytes(), content_type="application/json")
    page = client.post(url, {"file": upload, "dry_run": "on"})
    assert page.context["report"].dry_run and not page.context["error"]
    bad = client.post(url, {"file": SimpleUploadedFile("x.json", b"{}")})
    assert "Not a setup file" in page.content.decode() or bad.context["error"]
