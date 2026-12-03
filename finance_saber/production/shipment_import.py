"""Shipments from SmartUp's sales report («Конструктор отчётов по продажам»): read, match, load.

The report has a title block (period, organisation, filters), a header row — Дата
доставки (or Дата отгрузки), Организация, Название проекта, ТМЦ, Клиент, Количество
продажи, Сумма со скидкой/наценкой — and a closing ИТОГО row.

Each day, customer and project becomes one shipment document («SmartUp report»), its
lines the products with their quantity and amount (a product listed twice is added
up); its stock movements take the goods out of the warehouse. Loading a report again
finds each document by its key and updates its lines; a document cancelled here stays
cancelled. Products are matched by name, sales name or alias (product_lookup),
customers by company name or alias. Names the user matches by hand are remembered as
aliases, and names that aren't our products (resold water, say) as skipped names, so
the next report is matched by itself.
"""

import datetime
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

import openpyxl
from django.db import transaction
from django.utils.translation import gettext as _

from finance_saber.cashbook.models import Company, CompanyAlias

from .importer import clean, key
from .models import Product, ProductAlias, ProductShipment, ProductShipmentLine, SkippedName, product_lookup

SOURCE = "SmartUp"
COLUMNS = {  # field -> header prefixes (as matching keys)
    "date": ("датадоставки", "датаотгрузки"),
    "channel": ("названиепроекта",),
    "product": ("тмц",),
    "customer": ("клиент",),
    "quantity": ("количество",),
    "amount": ("сумма",),
    "price_list": ("типцены",),  # «экспорт USA», «KORZINKA», «21%»: in some layouts only
    "price": ("цена",),  # the price list's price: USD for an export one
}
OPTIONAL = ("channel", "price_list", "price")
# «БАЛАНС»'s «Конструктор отчетов» sheet: the same report pasted from its first line without the header — column A is
# the workbook's own grouping, then B the date, C the project, D the payment type, E the customer, F the product,
# G the price type, H the price, I the quantity, J the amount (its title lines in B1:B4). C is the organisation, not
# the project: with no project, a document takes the one loaded already for its day, customer and direction.
WORKBOOK_SHEET = key("Конструктор отчетов")
WORKBOOK_COLUMNS = {"date": 1, "channel": None, "customer": 4, "product": 5, "price_list": 6, "price": 7,
                    "quantity": 8, "amount": 9}  # fmt: skip
EXPORT = ("экспорт", "export")
TOTAL = key("ИТОГО")


class ReportError(Exception):
    """The file isn't a readable SmartUp sales report."""


@dataclass
class ReportRow:
    row: int
    date: datetime.date
    channel: str
    product: str
    customer: str
    quantity: int
    amount: Decimal  # UZS: SmartUp's «в базовой валюте», an export line's too (at SmartUp's rate)
    price_list: str = ""
    price: Decimal | None = None

    @property
    def is_export(self) -> bool:
        """Sold abroad: an export price list («экспорт USA», «экспорт в Кыргызстан»), or — a layout without the price
        list — a customer SmartUp names as export («… (Экспорт в Америку)»)."""
        text = (self.price_list or self.customer).casefold()
        return any(word in text for word in EXPORT)

    @property
    def usd_amount(self) -> Decimal | None:
        """An export line's amount in dollars: its price list's price × quantity (the price is in USD)."""
        if not self.is_export or not self.price_list or self.price is None:
            return None
        return (self.price * abs(self.quantity)).quantize(Decimal("0.0001"))

    def to_json(self) -> dict:
        return {**self.__dict__, "date": self.date.isoformat(), "amount": str(self.amount),
                "price": None if self.price is None else str(self.price)}  # fmt: skip

    @classmethod
    def from_json(cls, data: dict) -> "ReportRow":
        price = data.get("price")
        return cls(**{**data, "date": datetime.date.fromisoformat(data["date"]), "amount": Decimal(data["amount"]),
                      "price": None if price is None else Decimal(price)})  # fmt: skip


@dataclass
class Report:
    title: list[str] = field(default_factory=list)  # the lines above the table: period, filters
    rows: list[ReportRow] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def read_report(file) -> Report:
    """The report's lines; rows that can't be read are listed in ``errors``."""
    try:
        workbook = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # not a readable .xlsx
        raise ReportError(_("The file is not a readable .xlsx workbook.")) from error
    try:
        for sheet in workbook.worksheets:
            report = _parse(list(sheet.iter_rows(values_only=True)))
            if report is not None:
                return report
        for sheet in workbook.worksheets:  # «БАЛАНС»: the report pasted without its header
            if key(sheet.title) == WORKBOOK_SHEET:
                report = _parse(list(sheet.iter_rows(values_only=True)), WORKBOOK_COLUMNS)
                if report is not None and report.rows:
                    return report
    finally:
        workbook.close()
    raise ReportError(
        _("No SmartUp sales report found: the file needs the columns Дата доставки, ТМЦ, Клиент, Количество, Сумма, "
          "or a «Конструктор отчетов» sheet as in «БАЛАНС».")
    )  # fmt: skip


def _columns(header) -> dict[str, int] | None:
    found = {}
    for column, title in enumerate(header):
        title_key = key(title)
        for name, prefixes in COLUMNS.items():
            if name not in found and title_key and title_key.startswith(tuple(map(key, prefixes))):
                found[name] = column
                break
    for name in OPTIONAL:  # «Название проекта», «Тип цены», «Цена» are left out of some layouts of the report
        found.setdefault(name, None)
    return found if all(name in found for name in COLUMNS) else None


def _parse(rows, columns: dict | None = None) -> Report | None:
    """The report under its header row; with ``columns`` (no header: «БАЛАНС»), its rows at those columns."""
    if columns is not None:
        index = -1
        title = [clean(row[1]) for row in rows[:10] if row and len(row) > 1 and clean(row[1])]
    else:
        for index, header in enumerate(rows[:30]):  # noqa: B007 (used after the loop breaks)
            if columns := _columns(header):
                break
        else:
            return None
        title = [clean(row[0]) for row in rows[:index] if row and clean(row[0])]
    report = Report(title=title)
    for number, values in enumerate(rows[index + 1 :], start=index + 2):
        cell = {name: values[column] if column is not None and column < len(values) else None
                for name, column in columns.items()}  # fmt: skip
        if not any(clean(value) for value in cell.values()) or key(cell["date"]) == TOTAL:
            continue
        if index < 0 and _date(cell["date"]) is None:
            continue  # «БАЛАНС»: its own notes and formulas around the pasted report
        date, quantity, amount = _date(cell["date"]), _number(cell["quantity"]), _number(cell["amount"])
        if not quantity and not amount:
            continue  # a product listed with nothing shipped
        # A negative quantity is a return: its amount is negative too (or nothing).
        problems = [
            label for label, bad in (
                (_("date"), date is None),
                (_("product"), not clean(cell["product"])),
                (_("customer"), not clean(cell["customer"])),
                (_("quantity"), not quantity or quantity != quantity.to_integral_value()),
                (_("amount"), amount is None or (quantity and amount and (amount < 0) != (quantity < 0))),
            ) if bad
        ]  # fmt: skip
        if problems:
            report.errors.append(_("Row %(row)s: check %(fields)s.") % {"row": number, "fields": ", ".join(problems)})
            continue
        report.rows.append(
            ReportRow(
                row=number, date=date, channel=clean(cell["channel"]), product=clean(cell["product"]),
                customer=clean(cell["customer"]), quantity=int(quantity), amount=amount.quantize(Decimal("0.01")),
                price_list=clean(cell["price_list"]), price=_number(cell["price"]),
            )
        )  # fmt: skip
    return report


def _date(value) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.datetime.strptime(clean(value), "%d.%m.%Y").date()
    except ValueError:
        return None


def _number(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value).replace(" ", "").replace("\xa0", "").replace(",", "."))
    except InvalidOperation:
        return None


# --- Matching names ---------------------------------------------------------------------


@dataclass
class Matching:
    products: dict[str, Product | None]  # the report's product name -> product (None: skipped, not ours)
    customers: dict[str, Company]
    unknown_products: list[str]
    unknown_customers: list[str]

    @property
    def complete(self) -> bool:
        return not self.unknown_products and not self.unknown_customers


def company_lookup() -> dict[str, Company]:
    """{matching key: Company} for every company name and alias (head companies win a shared name)."""
    found = {}
    for alias in CompanyAlias.objects.select_related("company"):
        found.setdefault(key(alias.name), alias.company)
    for company in Company.objects.order_by("parent_id", "pk"):  # heads (no parent) first
        found.setdefault(key(company.name), company)
    return found


def match(rows: list[ReportRow]) -> Matching:
    products, companies = product_lookup(), company_lookup()
    skipped = {key(name) for name in SkippedName.objects.values_list("name", flat=True)}
    matching = Matching({}, {}, [], [])
    for row in rows:
        if row.product not in matching.products:
            product = products.get(key(row.product))
            matching.products[row.product] = product
            if product is None and key(row.product) not in skipped:
                matching.unknown_products.append(row.product)
        if row.customer not in matching.customers and row.customer not in matching.unknown_customers:
            if company := companies.get(key(row.customer)):
                matching.customers[row.customer] = company
            else:
                matching.unknown_customers.append(row.customer)
    return matching


def remember_product(name: str, product: Product | None):
    """Match a report's product name from now on: to ``product``, or skip it (None: not our product)."""
    if product is None:
        SkippedName.objects.get_or_create(name=name, defaults={"source": SOURCE})
    else:
        ProductAlias.objects.update_or_create(name=name, defaults={"product": product, "source": SOURCE})


def remember_customer(name: str, company: Company | None) -> Company:
    """Match a report's customer name from now on: to ``company``, or to a new company of that name."""
    if company is None:
        return Company.objects.create(name=name)
    if key(company.name) != key(name):
        CompanyAlias.objects.update_or_create(name=name, defaults={"company": company, "source": SOURCE})
    return company


# --- The documents a report makes ---------------------------------------------------------


@dataclass
class Document:
    key: str
    date: datetime.date
    customer: Company
    channel: str
    is_return: bool
    lines: dict[Product, list]  # product -> [quantity, amount (UZS), amount in USD or None], all positive
    existing: ProductShipment | None = None
    is_export: bool = False
    price_list: str = ""
    status: str = "new"  # new, changed, same, cancelled (cancelled here: left alone), closed (a closed month)

    @property
    def quantity(self) -> int:
        return sum(values[0] for values in self.lines.values())

    @property
    def amount(self) -> Decimal:
        return sum((values[1] for values in self.lines.values()), Decimal(0))

    @property
    def usd_amount(self) -> Decimal | None:
        amounts = [values[2] for values in self.lines.values()]
        return sum(amounts, Decimal(0)) if amounts and None not in amounts else None


@dataclass
class Plan:
    documents: list[Document]
    skipped_rows: int = 0  # rows of products that aren't ours
    period: tuple | None = None  # (first, last day) the report covers
    gone: list = field(default_factory=list)  # SmartUp documents of those days the report no longer has

    def count(self, status: str) -> int:
        return sum(document.status == status for document in self.documents)

    def stock_change(self) -> dict[int, int]:
        """{product id: units the load takes out of stock (negative: brings back)}, net of what is loaded already."""
        change = defaultdict(int)
        for document in self.documents:
            if document.status not in ("new", "changed"):
                continue
            sign = -1 if document.is_return else 1
            for product, (quantity, _amount, _usd) in document.lines.items():
                change[product.pk] += sign * quantity
            if document.existing:
                for line in document.existing.lines.all():
                    change[line.product_id] -= sign * line.quantity
        return change


PERIOD = re.compile(r"(\d{2}\.\d{2}\.\d{4})\s*-\s*(\d{2}\.\d{2}\.\d{4})")


def period(title: list[str], rows: list[ReportRow]) -> tuple | None:
    """The days the report covers: its title's date filter («Дата доставки: 26.10.2026-03.11.2026»), else the first
    and last day it has rows for."""
    for line in title:
        found = PERIOD.search(line or "")
        if found and "дата" in line.casefold():
            try:
                first, last = (datetime.datetime.strptime(value, "%d.%m.%Y").date() for value in found.groups())
            except ValueError:
                continue
            return (first, last) if first <= last else (last, first)
    dates = [row.date for row in rows]
    return (min(dates), max(dates)) if dates else None


def gone(grouped_keys, days: tuple | None) -> list:
    """The SmartUp documents of these days that the report no longer has (deleted or moved in SmartUp)."""
    if days is None:
        return []
    return list(
        ProductShipment.objects.filter(
            source=ProductShipment.Source.SMARTUP, is_cancelled=False, date__range=days,
            external_key__startswith="smartup:",
        ).exclude(external_key__in=list(grouped_keys)).select_related("customer").prefetch_related("lines__product")
        .order_by("date", "customer__name")
    )  # fmt: skip


def document_key(row: ReportRow) -> str:
    """One document per day, customer (as SmartUp names it), project and direction."""
    direction = ":return" if row.quantity < 0 else ""
    return f"smartup:{row.date.isoformat()}:{key(row.customer)}:{key(row.channel)}{direction}"


def _with_loaded_projects(grouped: dict) -> dict:
    """Documents with no project (the report pasted into «БАЛАНС» has none) under the key of the one loaded already
    for their day, customer and direction, whatever its project or the customer's spelling — so loading it updates
    that one, not a second. Cancelled ones aside; two such loaded: left as they are."""
    bare = [document for document in grouped.values() if not document.channel]
    if not bare:
        return grouped
    loaded = defaultdict(list)
    for external_key, channel, day, customer_id, is_return in ProductShipment.objects.filter(
            source=ProductShipment.Source.SMARTUP, is_cancelled=False, date__in={document.date for document in bare},
            external_key__startswith="smartup:",
    ).values_list("external_key", "channel", "date", "customer_id", "is_return"):  # fmt: skip
        loaded[(day, customer_id, is_return)].append((external_key, channel))
    found = {}
    for document_id, document in grouped.items():
        if not document.channel:
            same = loaded.get((document.date, document.customer.pk, document.is_return), [])
            if len(same) == 1 and same[0][0] not in grouped:
                document_id, document.channel = same[0]
                document.key = document_id
        found[document_id] = document
    return found


def plan(rows: list[ReportRow], matching: Matching, title: list[str] | None = None) -> Plan:
    """The documents the report makes and how each compares with what is already loaded."""
    grouped: dict[str, Document] = {}
    skipped = 0
    for row in rows:
        product = matching.products.get(row.product)
        if product is None:
            skipped += 1
            continue
        document_id = document_key(row)
        document = grouped.get(document_id)
        if document is None:
            customer = matching.customers[row.customer]
            document = grouped[document_id] = Document(
                document_id, row.date, customer, row.channel, row.quantity < 0, {}, is_export=row.is_export,
                price_list=row.price_list,
            )  # fmt: skip
        line = document.lines.setdefault(product, [0, Decimal(0), Decimal(0)])
        line[0] += abs(row.quantity)
        line[1] += abs(row.amount)
        usd = row.usd_amount
        line[2] = None if usd is None or line[2] is None else line[2] + usd
    grouped = _with_loaded_projects(grouped)
    existing = ProductShipment.objects.filter(external_key__in=grouped).prefetch_related("lines")
    for shipment in existing:
        document = grouped[shipment.external_key]
        document.existing = shipment
        loaded = {line.product_id: [line.quantity, line.amount, line.usd_amount] for line in shipment.lines.all()}
        wanted = {product.pk: values for product, values in document.lines.items()}
        same_header = (shipment.customer_id, shipment.date, shipment.is_export, shipment.price_list) == (
            document.customer.pk,
            document.date,
            document.is_export,
            document.price_list,
        )
        if shipment.is_cancelled:
            document.status = "cancelled"
        elif loaded == wanted and same_header:
            document.status = "same"
        else:
            document.status = "changed"
    from . import periods

    until = periods.closed_until()
    for document in grouped.values():  # a closed month stays as it was closed: its documents are left alone
        dates = [document.date] + ([document.existing.date] if document.existing else [])
        if document.status in ("new", "changed") and any(periods.is_closed(date, until) for date in dates):
            document.status = "closed"
    documents = sorted(grouped.values(), key=lambda document: (document.date, document.customer.name, document.channel))
    days = period(title or [], rows)
    left = [shipment for shipment in gone(grouped, days) if not periods.is_closed(shipment.date, until)]
    return Plan(documents, skipped, days, left)


def load(the_plan: Plan, user=None, cancel_gone: bool = False) -> Plan:
    """Save the new and changed documents and their stock movements, all or nothing; with ``cancel_gone``, also
    cancel the SmartUp documents of the report's days that it no longer has (kept, struck through, restorable)."""
    from django.db.models import Min

    from .models import ProductMove

    # The warehouse's first counted day: a document from then on moves stock, history loaded before included.
    stock_start = ProductMove.objects.filter(kind=ProductMove.Kind.OPENING, is_cancelled=False).aggregate(
        first=Min("date")
    )["first"]
    with transaction.atomic():
        if cancel_gone:
            for shipment in the_plan.gone:
                shipment.is_cancelled = True
                shipment.note = (_("Not in SmartUp's report of %(first)s–%(last)s any more") % {
                    "first": the_plan.period[0].strftime("%d.%m.%Y"), "last": the_plan.period[1].strftime("%d.%m.%Y"),
                })[:255]  # fmt: skip
                shipment.save(update_fields=["is_cancelled", "note"])
                shipment.rebuild_moves()
        for document in the_plan.documents:
            if document.status not in ("new", "changed"):
                continue
            shipment = document.existing or ProductShipment(
                external_key=document.key,
                source=ProductShipment.Source.SMARTUP,
                is_return=document.is_return,
                created_by=user,
            )
            shipment.date, shipment.customer, shipment.channel = document.date, document.customer, document.channel
            if stock_start is not None and document.date >= stock_start:
                shipment.affects_stock = True  # an old Sales-module record of a day the warehouse is counted for
            shipment.is_export, shipment.price_list = document.is_export, document.price_list[:100]
            shipment.note = f"SmartUp: {document.channel}"[:255] if document.channel else "SmartUp"
            shipment.save()
            shipment.assign_number()
            shipment.lines.all().delete()
            ProductShipmentLine.objects.bulk_create(
                ProductShipmentLine(
                    shipment=shipment, product=product, quantity=quantity, amount=amount, usd_amount=usd
                )
                for product, (quantity, amount, usd) in document.lines.items()
            )
            shipment.rebuild_moves()
    return the_plan
