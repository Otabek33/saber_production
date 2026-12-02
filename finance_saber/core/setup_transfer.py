"""Moving the setup — handbooks, codes, links and rules — from one copy of the app to another (local → server).

The server has live data, so nothing is copied by database id and nothing is deleted: each record is found by what
names it (a report line by its section and name, a company by its INN, SmartUp id or exact name, a material by its
name…) and created or updated to match the package. Running it again changes nothing.

What it carries (``SECTIONS``, in loading order): «Оборот» report lines, articles and categories (with their report
line), regions, companies (report code, «our company», short name — and those the other parts refer to), their
aliases, counterparties (article, category, region, company), cash desk settings, materials (kind, codes in
«Зона сборки», origin, price), services in recipes, landed-cost rules, «Дт-Кт» rows, service tariffs and the
distributors' compensation rows.

What it doesn't: the documents and figures of a month — cash and bank operations, receipts, shipments, «Дт-Кт»
entries, stock openings. Those come from their Excel files, uploaded on their pages (docs/usage.md, «Перенос на
сервер»).
"""

import datetime
import json
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import transaction

VERSION = 1


class SetupError(ValueError):
    """The file isn't a setup package."""


# --- References by name -------------------------------------------------------------------------------------------


def company_ref(company) -> dict | None:
    if company is None:
        return None
    return {"name": company.name, "inn": company.inn, "smartup_id": company.smartup_id,
            "parent_inn": company.parent.inn if company.parent_id else ""}  # fmt: skip


def find_company(ref: dict | None):
    """The company the reference names: by SmartUp id, then a head company's INN, then its exact name."""
    from finance_saber.cashbook.models import Company

    if not ref:
        return None
    if ref.get("smartup_id"):
        found = Company.objects.filter(smartup_id=ref["smartup_id"]).first()
        if found:
            return found
    if ref.get("inn") and not ref.get("parent_inn"):
        found = Company.objects.heads().filter(inn=ref["inn"]).first()
        if found:
            return found
    named = Company.objects.filter(name=ref.get("name", ""))
    if ref.get("parent_inn"):
        named = named.filter(parent__inn=ref["parent_inn"])
    elif ref.get("inn"):
        named = named.filter(inn=ref["inn"])
    return named.first()


def line_ref(line) -> list | None:
    return [line.section, line.name] if line else None


def find_line(ref):
    from finance_saber.reporting.models import ReportLine

    return ReportLine.objects.filter(section=ref[0], name=ref[1]).first() if ref else None


def _plain(value):
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, datetime.date):
        return value.isoformat()
    return value


def _decimal(value):
    return None if value in (None, "") else Decimal(str(value))


def _date(value):
    return datetime.date.fromisoformat(value) if value else None


# --- Export -------------------------------------------------------------------------------------------------------


def export() -> dict:
    """The package: every section's records, by name."""
    from finance_saber.cashbook.models import Article, CashDesk, Category, Company, CompanyAlias, Counterparty, Region
    from finance_saber.production.models import LandedRule, Material, RecipeLine, ServiceTariff
    from finance_saber.reporting.models import ReportLine
    from finance_saber.settlements.models import Compensation, DtKtRow

    rows = {}
    rows["report_lines"] = [
        {"section": line.section, "group": line.group, "name": line.name, "code": line.code,
         "position": line.position, "accrual": line.accrual, "is_active": line.is_active, "with_vat": line.with_vat}
        for line in ReportLine.objects.order_by("section", "position", "pk")
    ]  # fmt: skip
    rows["articles"] = [
        {"name": article.name, "kind": article.kind, "position": article.position,
         "in_cash_flow": article.in_cash_flow, "is_active": article.is_active}
        for article in Article.objects.order_by("position", "name")
    ]  # fmt: skip
    rows["categories"] = [
        {"article": category.article.name, "name": category.name, "report_line": line_ref(category.report_line),
         "is_active": category.is_active}
        for category in Category.objects.select_related("article", "report_line").order_by("article__name", "name")
    ]  # fmt: skip
    rows["regions"] = [
        {"name": region.name, "manager": region.manager, "is_active": region.is_active}
        for region in Region.objects.order_by("name")
    ]
    # Companies: those with something set here, and those the other sections name.
    from django.db.models import Q

    own = Q(report_code__isnull=False) | Q(is_own=True) | ~Q(short_name="")
    wanted = set(Company.objects.filter(own).values_list("pk", flat=True))
    from finance_saber.production.models import TransferPrice as Transfer

    for model, name in ((CompanyAlias, "company"), (Counterparty, "company"), (DtKtRow, "company"),
                        (Compensation, "company"), (ServiceTariff, "contractor"), (Transfer, "company")):  # fmt: skip
        wanted |= set(model.objects.exclude(**{f"{name}__isnull": True}).values_list(f"{name}_id", flat=True))
    companies = Company.objects.filter(pk__in=wanted).select_related("parent")
    rows["companies"] = [
        {**company_ref(company), "report_code": _plain(company.report_code), "is_own": company.is_own,
         "short_name": company.short_name}
        for company in companies.order_by("parent_id", "name")  # head companies first: a filial names its head
    ]  # fmt: skip
    rows["company_aliases"] = [
        {"name": alias.name, "company": company_ref(alias.company), "source": alias.source}
        for alias in CompanyAlias.objects.select_related("company__parent").order_by("name")
    ]
    rows["counterparties"] = [
        {"reference": item.reference, "name": item.name, "inn": item.inn, "account_number": item.account_number,
         "article": item.article.name if item.article_id else None,
         "category": [item.category.article.name, item.category.name] if item.category_id else None,
         "region": item.region.name if item.region_id else None, "company": company_ref(item.company)}
        for item in Counterparty.objects.select_related("article", "category__article", "region", "company__parent")
        .order_by("reference")
    ]  # fmt: skip
    rows["cash_desks"] = [
        {"slug": desk.slug, "name": desk.name, "kind": desk.kind, "accounts": desk.accounts, "position": desk.position,
         "in_fin_turnover": desk.in_fin_turnover, "is_active": desk.is_active}
        for desk in CashDesk.objects.order_by("position", "slug")
    ]  # fmt: skip
    rows["materials"] = [
        {"name": item.name, "unit": item.unit, "kind": item.kind, "report_code": item.report_code,
         "report_name": item.report_name, "origin": item.origin, "best_before": _plain(item.best_before),
         "shelf_life": item.shelf_life, "min_stock": _plain(item.min_stock), "price": _plain(item.price),
         "price_currency": item.price_currency, "is_active": item.is_active}
        for item in Material.objects.order_by("kind", "name")
    ]  # fmt: skip
    from finance_saber.production.models import ExciseGroup, Product

    rows["excise"] = [
        {"name": group.name, "note": group.note, "position": group.position,
         "rates": [[_plain(rate.date), _plain(rate.per_liter), rate.note] for rate in group.rates.order_by("date")]}
        for group in ExciseGroup.objects.prefetch_related("rates")
    ]  # fmt: skip
    rows["products"] = [
        {"name": item.name, "sales_name": item.sales_name, "volume": _plain(item.volume), "position": item.position,
         "shelf_life": item.shelf_life, "is_active": item.is_active, "is_bought": item.is_bought,
         "excise_group": item.excise_group.name if item.excise_group else None,
         "aliases": [[alias.name, alias.source] for alias in item.aliases.all()]}
        for item in Product.objects.select_related("excise_group").prefetch_related("aliases").order_by("position",
                                                                                                         "name")
    ]  # fmt: skip
    rows["service_recipes"] = [
        {"product": line.product.name, "service": line.material.name,
         "quantity_per_unit": _plain(line.quantity_per_unit), "allowed_loss": _plain(line.allowed_loss),
         "position": line.position}
        for line in RecipeLine.objects.filter(material__kind=Material.Kind.SERVICE)
        .select_related("product", "material").order_by("product__name", "material__name")
    ]  # fmt: skip
    rows["landed_rules"] = [
        {"kind": rule.kind, "line": line_ref(rule.line), "basis": rule.basis, "is_active": rule.is_active}
        for rule in LandedRule.objects.select_related("line").order_by("kind")
    ]
    rows["dtkt_rows"] = [
        {"section": row.section, "name": row.name, "position": row.position, "short_name": row.short_name,
         "company_code": _plain(row.company_code), "line": line_ref(row.line), "company": company_ref(row.company),
         "opening_month": _plain(row.opening_month), "opening": _plain(row.opening),
         "collects_vat": row.collects_vat, "collects_customs": row.collects_customs,
         "collects_excise": row.collects_excise, "is_active": row.is_active,
         "expense_line": line_ref(row.expense_line), "expense_from": row.expense_from}
        for row in DtKtRow.objects.select_related("line", "expense_line", "company__parent")
        .order_by("section", "position", "pk")
    ]  # fmt: skip
    rows["service_tariffs"] = [
        {"service": tariff.service.name, "contractor": company_ref(tariff.contractor), "price": _plain(tariff.price),
         "currency": tariff.currency, "vat_rate": _plain(tariff.vat_rate), "valid_from": _plain(tariff.valid_from),
         "note": tariff.note}
        for tariff in ServiceTariff.objects.select_related("service", "contractor__parent").order_by("valid_from")
    ]  # fmt: skip
    from finance_saber.production.models import TransferPrice

    rows["transfer_prices"] = [
        {"company": company_ref(item.company), "product": item.product.name, "price": _plain(item.price),
         "valid_from": _plain(item.valid_from), "note": item.note}
        for item in TransferPrice.objects.select_related("company__parent", "product").order_by("valid_from")
    ]  # fmt: skip
    from finance_saber.reporting.models import BalanceInput

    rows["balance_inputs"] = [
        {"month": _plain(item.month), "code": item.code, "amount": _plain(item.amount), "note": item.note}
        for item in BalanceInput.objects.order_by("month", "code")
    ]
    rows["compensations"] = [
        {"month": _plain(item.month), "region": item.region, "name": item.name, "company": company_ref(item.company),
         **{name: _plain(getattr(item, name)) for name in COMPENSATION_FIGURES}, "note": item.note}
        for item in Compensation.objects.select_related("company__parent").order_by("month", "region", "name")
    ]  # fmt: skip
    return {"format": "finance_saber.setup", "version": VERSION, "exported": datetime.date.today().isoformat(),
            "sections": rows}  # fmt: skip


COMPENSATION_FIGURES = ("share", "omd", "promotions", "defects", "salaries_typed", "sales_typed", "vat_rate")


def dumps(package: dict) -> str:
    return json.dumps(package, ensure_ascii=False, indent=1, default=_plain)


# --- Load ---------------------------------------------------------------------------------------------------------


@dataclass
class Tally:
    created: int = 0
    updated: int = 0
    unchanged: int = 0


@dataclass
class Report:
    tallies: dict = field(default_factory=dict)  # section: Tally
    problems: list = field(default_factory=list)  # (section, record name, what)
    dry_run: bool = False

    def rows(self):
        return [(SECTION_LABELS[name], tally) for name, tally in self.tallies.items()]


def _apply(obj, values: dict) -> bool:
    """Set the values that differ; True if any did."""
    changed = False
    for name, value in values.items():
        if getattr(obj, name) != value:
            setattr(obj, name, value)
            changed = True
    return changed


def _upsert(tally: Tally, model, lookup: dict, values: dict):
    obj = model.objects.filter(**lookup).first()
    if obj is None:
        obj = model.objects.create(**lookup, **values)
        tally.created += 1
    elif _apply(obj, values):
        obj.save()
        tally.updated += 1
    else:
        tally.unchanged += 1
    return obj


class Loader:
    def __init__(self, report: Report):
        self.report = report

    def problem(self, section, name, what):
        self.report.problems.append((SECTION_LABELS[section], str(name), what))

    def company(self, section, name, ref):
        if ref is None:
            return None, True
        found = find_company(ref)
        if found is None:
            self.problem(section, name, f"company not found: {ref.get('name')} (INN {ref.get('inn') or '—'})")
            return None, False
        return found, True

    def report_lines(self, rows, tally):
        from finance_saber.reporting.models import ReportLine

        for row in rows:
            values = {key: row[key] for key in ("group", "position", "accrual", "is_active")}
            values["with_vat"] = row.get("with_vat", False)
            line = ReportLine.objects.filter(section=row["section"], name=row["name"]).first()
            code = row.get("code")
            if code is not None and ReportLine.objects.filter(code=code).exclude(pk=line.pk if line else None).exists():
                self.problem("report_lines", row["name"], f"code {code} is another line's here: left as it is")
            else:
                values["code"] = code
            _upsert(tally, ReportLine, {"section": row["section"], "name": row["name"]}, values)

    def articles(self, rows, tally):
        from finance_saber.cashbook.models import Article

        for row in rows:
            values = {key: row[key] for key in ("kind", "position", "in_cash_flow", "is_active")}
            _upsert(tally, Article, {"name": row["name"]}, values)

    def categories(self, rows, tally):
        from finance_saber.cashbook.models import Article, Category

        for row in rows:
            article = Article.objects.filter(name=row["article"]).first()
            if article is None:
                self.problem("categories", row["name"], f"article not found: {row['article']}")
                continue
            line = find_line(row["report_line"])
            if row["report_line"] and line is None:
                self.problem("categories", row["name"], f"report line not found: {' › '.join(row['report_line'])}")
                continue
            _upsert(tally, Category, {"article": article, "name": row["name"]},
                    {"report_line": line, "is_active": row["is_active"]})  # fmt: skip

    def regions(self, rows, tally):
        from finance_saber.cashbook.models import Region

        for row in rows:
            _upsert(tally, Region, {"name": row["name"]}, {"manager": row["manager"], "is_active": row["is_active"]})

    def companies(self, rows, tally):
        from finance_saber.cashbook.models import Company

        for row in rows:
            values = {"report_code": _decimal(row["report_code"]), "is_own": row["is_own"],
                      "short_name": row["short_name"]}  # fmt: skip
            company = find_company(row)
            if company is None:
                parent = Company.objects.heads().filter(inn=row["parent_inn"]).first() if row["parent_inn"] else None
                if row["parent_inn"] and parent is None:
                    self.problem("companies", row["name"], f"head company not found: INN {row['parent_inn']}")
                    continue
                Company.objects.create(name=row["name"], inn=row["inn"], smartup_id=row["smartup_id"], parent=parent,
                                       **values)  # fmt: skip
                tally.created += 1
            elif _apply(company, values):
                company.save()
                tally.updated += 1
            else:
                tally.unchanged += 1

    def company_aliases(self, rows, tally):
        from finance_saber.cashbook.models import CompanyAlias

        for row in rows:
            company, ok = self.company("company_aliases", row["name"], row["company"])
            if ok:
                _upsert(tally, CompanyAlias, {"name": row["name"]}, {"company": company, "source": row["source"]})

    def counterparties(self, rows, tally):
        from finance_saber.cashbook.models import Article, Category, Counterparty, Region

        for row in rows:
            company, ok = self.company("counterparties", row["name"], row["company"])
            if not ok:
                continue
            article = Article.objects.filter(name=row["article"]).first() if row["article"] else None
            category = (Category.objects.filter(article__name=row["category"][0], name=row["category"][1]).first()
                        if row["category"] else None)  # fmt: skip
            region = Region.objects.filter(name=row["region"]).first() if row["region"] else None
            values = {"name": row["name"], "inn": row["inn"], "account_number": row["account_number"],
                      "article": article, "category": category, "region": region, "company": company}  # fmt: skip
            _upsert(tally, Counterparty, {"reference": row["reference"]}, values)

    def cash_desks(self, rows, tally):
        from finance_saber.cashbook.models import CashDesk

        for row in rows:
            values = {key: row[key] for key in ("name", "kind", "accounts", "position", "in_fin_turnover", "is_active")}
            if CashDesk.objects.filter(name=row["name"]).exclude(slug=row["slug"]).exists():
                values.pop("name")  # another desk has the name here: keep this one's
            _upsert(tally, CashDesk, {"slug": row["slug"]}, values)

    def materials(self, rows, tally):
        from finance_saber.production.models import Material

        for row in rows:
            values = {key: row[key] for key in ("unit", "kind", "report_code", "report_name", "origin", "shelf_life",
                                                 "price_currency", "is_active")}  # fmt: skip
            values |= {"best_before": _date(row["best_before"]), "min_stock": _decimal(row["min_stock"]),
                       "price": _decimal(row["price"])}  # fmt: skip
            _upsert(tally, Material, {"name": row["name"]}, values)

    def excise(self, rows, tally):
        """The excise groups by name, each with its rates per litre by month."""
        from finance_saber.production.models import ExciseGroup, ExciseRate

        for row in rows:
            values = {"note": row["note"], "position": row["position"]}
            group = _upsert(tally, ExciseGroup, {"name": row["name"]}, values)
            for date, per_liter, note in row["rates"]:
                _upsert(tally, ExciseRate, {"group": group, "date": _date(date)},
                        {"per_liter": _decimal(per_liter), "note": note})  # fmt: skip

    def products(self, rows, tally):
        """Finished goods by name, with their other names; a name now a product's is no longer skipped on import."""
        from finance_saber.production.models import ExciseGroup, Product, ProductAlias, SkippedName

        for row in rows:
            values = {"sales_name": row["sales_name"], "volume": _decimal(row["volume"]), "position": row["position"],
                      "shelf_life": row["shelf_life"], "is_active": row["is_active"],
                      "is_bought": row.get("is_bought", False)}  # fmt: skip
            if "excise_group" in row:
                values["excise_group"] = ExciseGroup.objects.filter(name=row["excise_group"]).first()
            product = _upsert(tally, Product, {"name": row["name"]}, values)
            names = [row["name"], row["sales_name"]]
            for name, source in row.get("aliases", []):
                alias = ProductAlias.objects.filter(name=name).first()
                if alias is None:
                    ProductAlias.objects.create(name=name, product=product, source=source)
                elif alias.product_id != product.pk:
                    self.problem("products", name, f"already another product's name here: {alias.product}")
                names.append(name)
            SkippedName.objects.filter(name__in=[name for name in names if name]).delete()

    def service_recipes(self, rows, tally):
        from finance_saber.production.models import Material, Product, RecipeLine

        for row in rows:
            product = Product.objects.filter(name=row["product"]).first()
            service = Material.objects.filter(name=row["service"]).first()
            if product is None or service is None:
                self.problem("service_recipes", f"{row['product']} · {row['service']}", "product or service not found")
                continue
            values = {"quantity_per_unit": _decimal(row["quantity_per_unit"]),
                      "allowed_loss": _decimal(row["allowed_loss"])}  # fmt: skip
            line = RecipeLine.objects.filter(product=product, material=service).first()
            if line is None:
                last = product.recipe.order_by("-position").values_list("position", flat=True).first() or 0
                RecipeLine.objects.create(product=product, material=service, position=last + 1, **values)
                tally.created += 1
            elif _apply(line, values):
                line.save()
                tally.updated += 1
            else:
                tally.unchanged += 1

    def landed_rules(self, rows, tally):
        from finance_saber.production.models import LandedRule

        for row in rows:
            line = find_line(row["line"])
            if line is None:
                self.problem("landed_rules", row["kind"], f"report line not found: {row['line']}")
                continue
            _upsert(tally, LandedRule, {"kind": row["kind"], "line": line},
                    {"basis": row["basis"], "is_active": row["is_active"]})  # fmt: skip

    def dtkt_rows(self, rows, tally):
        from finance_saber.settlements.models import DtKtRow

        for row in rows:
            company, ok = self.company("dtkt_rows", row["name"], row["company"])
            line = find_line(row["line"])
            if not ok or (row["line"] and line is None):
                if row["line"] and line is None:
                    self.problem("dtkt_rows", row["name"], f"report line not found: {row['line']}")
                continue
            values = {"position": row["position"], "short_name": row["short_name"],
                      "company_code": _decimal(row["company_code"]), "line": line, "company": company,
                      "opening_month": _date(row["opening_month"]), "opening": _decimal(row["opening"]),
                      "collects_vat": row["collects_vat"], "collects_customs": row["collects_customs"],
                      "collects_excise": row.get("collects_excise", False),
                      "is_active": row["is_active"], "expense_line": find_line(row.get("expense_line")),
                      "expense_from": row.get("expense_from", "all")}  # fmt: skip
            _upsert(tally, DtKtRow, {"section": row["section"], "name": row["name"]}, values)

    def service_tariffs(self, rows, tally):
        from finance_saber.production.models import Material, ServiceTariff

        for row in rows:
            name = f"{row['service']} · {row['contractor']['name']}"
            service = Material.objects.filter(name=row["service"]).first()
            contractor, ok = self.company("service_tariffs", name, row["contractor"])
            if service is None or not ok:
                if service is None:
                    self.problem("service_tariffs", name, "service not found")
                continue
            values = {"price": _decimal(row["price"]), "currency": row["currency"],
                      "vat_rate": _decimal(row["vat_rate"]), "note": row["note"]}  # fmt: skip
            key = {"service": service, "contractor": contractor, "valid_from": _date(row["valid_from"])}
            _upsert(tally, ServiceTariff, key, values)

    def transfer_prices(self, rows, tally):
        from finance_saber.production.models import Product, TransferPrice

        for row in rows:
            name = f"{row['company']['name']} · {row['product']}"
            company, ok = self.company("transfer_prices", name, row["company"])
            product = Product.objects.filter(name=row["product"]).first()
            if not ok or product is None:
                if product is None:
                    self.problem("transfer_prices", name, "product not found")
                continue
            key = {"company": company, "product": product, "valid_from": _date(row["valid_from"])}
            _upsert(tally, TransferPrice, key, {"price": _decimal(row["price"]), "note": row["note"]})

    def balance_inputs(self, rows, tally):
        """The balance sheet figures finance typed (fixed assets, capital…), by month and line."""
        from finance_saber.reporting.models import BalanceInput

        for row in rows:
            _upsert(tally, BalanceInput, {"month": _date(row["month"]), "code": row["code"]},
                    {"amount": _decimal(row["amount"]), "note": row["note"]})  # fmt: skip

    def compensations(self, rows, tally):
        from finance_saber.settlements.models import Compensation

        for row in rows:
            company, ok = self.company("compensations", row["name"], row["company"])
            if not ok:
                continue
            values = {name: _decimal(row[name]) for name in COMPENSATION_FIGURES}
            values |= {"company": company, "note": row["note"]}
            _upsert(tally, Compensation, {"month": _date(row["month"]), "region": row["region"], "name": row["name"]},
                    values)  # fmt: skip


SECTIONS = ("report_lines", "articles", "categories", "regions", "companies", "company_aliases", "counterparties",
            "cash_desks", "materials", "excise", "products", "service_recipes", "landed_rules", "dtkt_rows",
            "service_tariffs", "transfer_prices", "balance_inputs", "compensations")  # fmt: skip
SECTION_LABELS = {
    "report_lines": "Report lines («Оборот»)", "articles": "Articles", "categories": "Categories",
    "regions": "Regions", "companies": "Companies (codes, ours)", "company_aliases": "Company aliases",
    "counterparties": "Counterparties", "cash_desks": "Cash desks", "materials": "Materials",
    "excise": "Excise groups and rates",
    "products": "Finished goods", "service_recipes": "Services in recipes", "landed_rules": "Landed-cost rules",
    "dtkt_rows": "«Дт-Кт» rows",
    "service_tariffs": "Service tariffs", "transfer_prices": "Transfer prices",
    "balance_inputs": "Balance sheet figures", "compensations": "Distributors' compensations",
}  # fmt: skip


def read(data: bytes | str) -> dict:
    try:
        package = json.loads(data)
    except (ValueError, UnicodeDecodeError) as error:
        raise SetupError(f"Not a setup file: {error}") from error
    if not isinstance(package, dict) or package.get("format") != "finance_saber.setup":
        raise SetupError("Not a setup file: export it with «Download the setup» or manage.py export_setup.")
    if package.get("version", 0) > VERSION:
        raise SetupError("The file comes from a newer version of the app: deploy it first.")
    return package


def load(package: dict, dry_run: bool = False) -> Report:
    """Create or update every record of the package, section by section; all or nothing. Nothing is deleted."""
    report = Report(dry_run=dry_run)
    loader = Loader(report)
    sections = package.get("sections", {})
    with transaction.atomic():
        for name in SECTIONS:
            tally = report.tallies.setdefault(name, Tally())
            getattr(loader, name)(sections.get(name, []), tally)
        if dry_run:
            transaction.set_rollback(True)
    return report


def summary(report: Report) -> Counter:
    total = Counter()
    for tally in report.tallies.values():
        total.update({"created": tally.created, "updated": tally.updated, "unchanged": tally.unchanged})
    return total
