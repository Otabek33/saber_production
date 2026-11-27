"""Loading local material receipts from the journal kept from 1C: the «Местный» sheet of the «БАЛАНС» workbook.

The sheet's journal (under its heading row «Код | № | Месяц | Дата | № С/Ф | Поставщик | Наименование |
Кол-во | Цена без НДС | Сумма | НДС | Сумма НДС | Цена с НДС | Сумма с НДС | Курс …») has one row per
material of a supplier's invoice. A 1C export with the same headings loads the same way, from any sheet.

Each invoice (supplier and «№ С/Ф»; without a number, the supplier and the date) becomes one
MaterialReceipt, as if typed in Production › Material receipts:

* its lines are the materials, found by their code in the report («Код», as in «Зона сборки»), else by
  name; the amount is «Сумма с НДС», in UZS;
* each line's VAT rate is its «Сумма НДС» against «Сумма» (12%, or 0 without VAT);
* its USD rate for settlements is the row's «Курс», so «Дт-Кт» counts it exactly as the sheet did.

An invoice dated before a material's opening balance doesn't add to the stock (the count already holds
it): it prices the material and counts in the supplier's settlements. An invoice already in the system
(the same supplier and number) is left as it is. Rows whose supplier
or material isn't found are listed and not loaded: add the company or the material and load again.
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import openpyxl
from django.db import IntegrityError, transaction
from django.utils.translation import gettext as _

from finance_saber.cashbook.company_codes import normal
from finance_saber.cashbook.handbooks import HandbookError
from finance_saber.cashbook.models import Company, CompanyAlias

from .importer import key as material_key
from .models import Material, MaterialReceipt, MaterialReceiptLine
from .periods import PeriodClosed

ZERO = Decimal(0)
CENT = Decimal("0.01")
SHEET = "Местный"
# Heading (lower case) → field. The first «Сумма» is the amount without VAT; «Сумма» again after «Курс»
# is the same in USD, which isn't read.
COLUMNS = {
    "код": "code",
    "дата": "date",
    "№ с/ф": "number",
    "поставщик": "supplier",
    "наименование": "name",
    "кол-во": "quantity",
    "сумма": "net",
    "сумма ндс": "vat",
    "сумма с ндс": "gross",
    "курс": "rate",
}
REQUIRED = {"date", "supplier", "quantity", "gross"}


@dataclass
class JournalRow:
    line: int  # on the sheet
    date: datetime.date
    number: str
    supplier: str
    code: str
    name: str
    quantity: Decimal
    net: Decimal
    vat: Decimal
    gross: Decimal
    rate: Decimal | None
    company: Company | None = None
    material: Material | None = None


@dataclass
class Invoice:
    company: Company
    number: str
    date: datetime.date
    rows: list = field(default_factory=list)
    receipt: MaterialReceipt | None = None
    status: str = ""  # "created", "exists", or why it wasn't loaded

    @property
    def gross(self) -> Decimal:
        return sum((row.gross for row in self.rows), ZERO)

    @property
    def vat(self) -> Decimal:
        return sum((row.vat for row in self.rows), ZERO)

    @property
    def net(self) -> Decimal:
        return self.gross - self.vat

    @property
    def vat_rate(self) -> Decimal:
        return (self.vat / self.net * 100).quantize(CENT, rounding=ROUND_HALF_UP) if self.net else ZERO

    @property
    def rate(self) -> Decimal | None:
        """UZS per USD: the rows' own rate (an invoice's rows share one), weighted by amount."""
        rated = [row for row in self.rows if row.rate]
        if not rated:
            return None
        gross = sum((row.gross for row in rated), ZERO)
        usd = sum((row.gross / row.rate for row in rated), ZERO)
        return (gross / usd).quantize(Decimal("0.0001")) if usd else rated[0].rate

    @property
    def net_usd(self) -> Decimal | None:
        return self.net / self.rate if self.rate else None

    @property
    def vat_usd(self) -> Decimal | None:
        return self.vat / self.rate if self.rate else None


@dataclass
class JournalImport:
    month: datetime.date | None
    invoices: list = field(default_factory=list)
    unknown_suppliers: dict = field(default_factory=dict)  # name: rows
    unknown_materials: dict = field(default_factory=dict)  # (code, name): rows
    skipped: int = 0  # rows of other months
    saved: bool = False

    @property
    def created(self) -> list:
        return [invoice for invoice in self.invoices if invoice.status == "created"]

    @property
    def existing(self) -> list:
        return [invoice for invoice in self.invoices if invoice.status == "exists"]

    @property
    def refused(self) -> list:
        return [invoice for invoice in self.invoices if invoice.status not in ("created", "exists")]


def _number(value) -> Decimal | None:
    if value is None or isinstance(value, str) and (not value.strip() or value.startswith("#")):
        return None
    try:
        return Decimal(str(value).replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return " ".join(str(value).split())


def _date(value) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if isinstance(value, str):
        for pattern in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
            try:
                return datetime.datetime.strptime(value.strip(), pattern).date()
            except ValueError:
                continue
    return None


def _layout(heading: tuple) -> dict | None:
    """{field: column} from a heading row, or None if it isn't the journal's."""
    found = {}
    for index, value in enumerate(heading):
        key = COLUMNS.get(_text(value).lower())
        if key and key not in found:  # the first «Сумма», «Наименование»…: the UZS ones
            found[key] = index
    return found if REQUIRED <= found.keys() else None


def read(file) -> list[JournalRow]:
    """The journal's rows: the «Местный» sheet, else the first sheet with its headings."""
    try:
        workbook = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # not a readable .xlsx
        raise HandbookError(_("The file is not a readable .xlsx workbook.")) from error
    try:
        names = [SHEET] if SHEET in workbook.sheetnames else workbook.sheetnames
        for name in names:
            rows = list(workbook[name].iter_rows(values_only=True))
            for start, heading in enumerate(rows):
                layout = _layout(heading)
                if layout:
                    return list(_rows(rows, start, layout))
    finally:
        workbook.close()
    raise HandbookError(
        _("No local receipts journal in the file: a sheet «%(sheet)s», or headings «Дата», «Поставщик», «Кол-во» "
          "and «Сумма с НДС».") % {"sheet": SHEET}
    )  # fmt: skip


def _rows(rows, start, layout):
    def cell(values, key):
        index = layout.get(key)
        return values[index] if index is not None and index < len(values) else None

    for offset, values in enumerate(rows[start + 1 :], start=start + 2):
        date, quantity, gross = _date(cell(values, "date")), _number(cell(values, "quantity")), _number(
            cell(values, "gross"))  # fmt: skip
        supplier = _text(cell(values, "supplier"))
        if not date or not supplier or not quantity or quantity <= 0 or gross is None or gross < 0:
            continue
        vat = _number(cell(values, "vat"))
        net = _number(cell(values, "net"))
        if vat is None:
            vat = gross - net if net is not None else ZERO
        rate = _number(cell(values, "rate"))
        yield JournalRow(
            line=offset, date=date, number=_text(cell(values, "number")), supplier=supplier,
            code=_text(cell(values, "code")), name=_text(cell(values, "name")), quantity=quantity,
            net=gross - vat, vat=vat, gross=gross, rate=rate if rate and rate > 0 else None,
        )  # fmt: skip


def _companies() -> dict:
    """{normal name: company} of the companies and their aliases."""
    found = {}
    for company in Company.objects.filter(is_own=False):
        found.setdefault(normal(company.name), company)
    for alias in CompanyAlias.objects.select_related("company"):
        found.setdefault(normal(alias.name), alias.company)
    return found


def _materials():
    by_code, by_name = {}, {}
    for material in Material.objects.all():
        if material.report_code:
            by_code.setdefault(material.report_code.strip().lower(), material)
        for name in (material.name, material.report_name):
            if name:
                by_name.setdefault(material_key(name), material)
    return by_code, by_name


def load(file, month: datetime.date | None = None, user=None, dry_run=False) -> JournalImport:
    """Load the journal's invoices (of ``month`` only, if given) as material receipts."""
    rows = read(file)
    result = JournalImport(month=month.replace(day=1) if month else None)
    companies = _companies()
    by_code, by_name = _materials()
    invoices: dict[tuple, Invoice] = {}
    for row in rows:
        if result.month and row.date.replace(day=1) != result.month:
            result.skipped += 1
            continue
        row.company = companies.get(normal(row.supplier))
        row.material = by_code.get(row.code.lower()) or by_name.get(material_key(row.name)) or (
            by_name.get(material_key(row.code)) if row.code else None)  # fmt: skip
        if row.company is None:
            result.unknown_suppliers.setdefault(row.supplier, []).append(row)
        if row.material is None:
            result.unknown_materials.setdefault((row.code, row.name), []).append(row)
        if row.company is None or row.material is None:
            continue
        number = (row.number or _("w/n %(date)s") % {"date": row.date.strftime("%d.%m.%Y")}).upper()[:50]
        key = (row.company.pk, number)
        invoice = invoices.setdefault(key, Invoice(company=row.company, number=number, date=row.date))
        invoice.date = min(invoice.date, row.date)
        invoice.rows.append(row)
    result.invoices = sorted(invoices.values(), key=lambda invoice: (invoice.date, invoice.number))

    existing = {
        (supplier, number): pk
        for pk, supplier, number in MaterialReceipt.objects.posted().values_list("pk", "supplier_id", "number")
    }
    with transaction.atomic():
        for invoice in result.invoices:
            pk = existing.get((invoice.company.pk, invoice.number))
            if pk:
                invoice.status, invoice.receipt = "exists", MaterialReceipt.objects.get(pk=pk)
                continue
            lines = defaultdict(lambda: [ZERO, ZERO, ZERO])  # material: quantity, amount, VAT (a line each)
            for row in invoice.rows:
                lines[row.material][0] += row.quantity
                lines[row.material][1] += row.gross
                lines[row.material][2] += row.vat
            try:
                with transaction.atomic():
                    receipt = MaterialReceipt.objects.create(
                        date=invoice.date, supplier=invoice.company, number=invoice.number,
                        usd_rate=invoice.rate, created_by=user,
                        note=_("From the local receipts journal"),
                    )  # fmt: skip
                    for material, (quantity, amount, vat) in lines.items():
                        amount = amount.quantize(CENT, rounding=ROUND_HALF_UP)
                        rate = (
                            (vat / (amount - vat) * 100).quantize(CENT, rounding=ROUND_HALF_UP)
                            if amount > vat
                            else ZERO
                        )
                        MaterialReceiptLine.objects.create(receipt=receipt, material=material, quantity=quantity,
                                                           amount=amount, currency_amount=amount,
                                                           vat_rate=rate)  # fmt: skip
                    receipt.rebuild_moves(before_opening=False)  # already in the opening count
            except PeriodClosed as error:
                invoice.status = error.messages[0]
            except IntegrityError:
                invoice.status = _("The same number is already in the system.")
            else:
                invoice.status, invoice.receipt = "created", receipt
        if dry_run:
            transaction.set_rollback(True)
        else:
            result.saved = True
    return result
