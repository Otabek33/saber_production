"""Loading a month of imports from the «Импорт» sheet of the «БАЛАНС» workbook: the invoices, the costs of bringing
the goods in, and the customs declarations (ГТД).

The sheet has, for the month:

* a row per material: the supplier («Болл», «Казалпак», «Дохлер» in column A), the material's code (as in
  «Зона сборки»), «Кол-во», «Цена» and «Сумма» in USD, as invoiced;
* in row 1 over the cost columns, each cost's total in USD: «Комиссия», «Авиа келган», «Прочие», «Транс имп»,
  «Дек/сер/и дурги услуги», «Там НАЛ», «Транс мест»;
* on the right, the ГТД list: «№ ГТД», «Сбор», «Пошлина», «Аксиз», «НДС», in UZS.

What it becomes:

* a material receipt in USD per supplier (its rows with a quantity), at the sheet's rate (D1), dated the month's
  last ГТД (else its last day), without VAT; stock isn't added for what the opening count already holds;
* a landed cost per cost total — unless a LandedRule counts that kind from «Оборот» (import transport,
  certificates: the sheet takes them from there too) — shared out among all the month's import receipts as the
  sheet does: by quantity for air freight and local transport, by value for the rest. «Транс имп» is shared out
  as its whole total: the sheet's own formula takes the ГТД total there instead (a mistake), so its per-unit
  costs differ by that;
* per ГТД, its fee, duty and excise as landed costs (by value), and its VAT as import VAT (offset, not a cost).

Loading the month again replaces what was loaded for it. A supplier not in Companies is added (by its «Дт-Кт» row
of «Импорт», whose short name the sheet uses), with the sheet's name as its alias; that row takes it as its firm,
so the receipts are its warehouse in «Дт-Кт».
"""

import datetime
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import openpyxl
from django.db import transaction
from django.utils.translation import gettext as _

from finance_saber.cashbook.company_codes import normal
from finance_saber.cashbook.handbooks import HandbookError
from finance_saber.cashbook.models import Company, CompanyAlias

from .importer import key as material_key
from .models import LandedCost, LandedRule, Material, MaterialReceipt, MaterialReceiptLine

ZERO = Decimal(0)
CENT = Decimal("0.01")
SHEET = "Импорт"
MARK = "Из листа «Импорт»"  # a receipt or cost loaded from the sheet; loading the month again replaces them
NUMBER = "ИМП-{supplier}-{month:%m.%Y}"
GTD = re.compile(r"^\s*\d+/(\d{2})\.(\d{2})\.(\d{4})/\d+\s*$")
COSTS = {  # heading in row 2 (lower case) → kind, basis
    "комиссия": (LandedCost.Kind.COMMISSION, LandedCost.Basis.VALUE),
    "авиа келган": (LandedCost.Kind.AIR, LandedCost.Basis.QUANTITY),
    "прочие": (LandedCost.Kind.OTHER, LandedCost.Basis.VALUE),
    "транс имп": (LandedCost.Kind.TRANSPORT_IMPORT, LandedCost.Basis.VALUE),
    "дек/сер/и дурги услуги": (LandedCost.Kind.BROKER, LandedCost.Basis.VALUE),
    "дек/сер/и другие услуги": (LandedCost.Kind.BROKER, LandedCost.Basis.VALUE),
    "там нал": (LandedCost.Kind.CUSTOMS_CASH, LandedCost.Basis.VALUE),
    "транс мест": (LandedCost.Kind.TRANSPORT_LOCAL, LandedCost.Basis.QUANTITY),
}
GTD_COSTS = {"сбор": LandedCost.Kind.CUSTOMS_FEE, "пошлина": LandedCost.Kind.DUTY, "аксиз": LandedCost.Kind.EXCISE,
             "акциз": LandedCost.Kind.EXCISE, "ндс": LandedCost.Kind.IMPORT_VAT}  # fmt: skip


def _number(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            return Decimal(value.replace(" ", "").replace(",", ".")) if value.strip() else None
        except InvalidOperation:
            return None
    return Decimal(str(value))


def _text(value) -> str:
    return " ".join(str(value).split()) if value is not None else ""


@dataclass
class SheetLine:
    row: int
    supplier: str
    code: str
    name: str
    quantity: Decimal
    usd: Decimal
    material: Material | None = None
    sheet_unit: Decimal | None = None  # the sheet's «С/С», USD per unit


@dataclass
class Declaration:
    number: str
    date: datetime.date | None
    amounts: dict  # kind: UZS


@dataclass
class ImportSheet:
    month: datetime.date
    rate: Decimal | None
    lines: list = field(default_factory=list)
    costs: dict = field(default_factory=dict)  # kind: (USD, basis)
    declarations: list = field(default_factory=list)
    sheet_total: Decimal | None = None  # «Итого» of the sheet, USD
    receipts: list = field(default_factory=list)
    created_suppliers: list = field(default_factory=list)
    unknown_materials: list = field(default_factory=list)
    from_turnover: list = field(default_factory=list)  # row-1 kinds left to «Оборот» (LandedRule)
    saved: bool = False

    @property
    def invoice_usd(self) -> Decimal:
        return sum((line.usd for line in self.lines), ZERO)

    @property
    def costs_usd(self) -> Decimal:
        return sum((amount for amount, _basis in self.costs.values()), ZERO)

    @property
    def customs_uzs(self) -> Decimal:
        return sum((amount for item in self.declarations for kind, amount in item.amounts.items()
                    if kind != LandedCost.Kind.IMPORT_VAT), ZERO)  # fmt: skip

    @property
    def import_vat_uzs(self) -> Decimal:
        return sum((item.amounts.get(LandedCost.Kind.IMPORT_VAT, ZERO) for item in self.declarations), ZERO)


def read(file, month: datetime.date) -> ImportSheet:
    try:
        workbook = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # not a readable .xlsx
        raise HandbookError(_("The file is not a readable .xlsx workbook.")) from error
    try:
        if SHEET not in workbook.sheetnames:
            raise HandbookError(_("The workbook has no sheet «%(sheet)s».") % {"sheet": SHEET})
        rows = [tuple(row) for row in workbook[SHEET].iter_rows(values_only=True)]
    finally:
        workbook.close()
    if len(rows) < 3:
        raise HandbookError(_("The sheet «%(sheet)s» is empty.") % {"sheet": SHEET})
    top, heading = rows[0], [_text(value).lower() for value in rows[1]]

    def column(name):
        return heading.index(name) if name in heading else None

    quantity, amount, total, unit = column("кол-во"), column("сумма"), column("итого"), column("с/с")
    if quantity is None or amount is None:
        raise HandbookError(
            _("The sheet «%(sheet)s» has no «Кол-во» and «Сумма» headings in row 2.") % {"sheet": SHEET}
        )
    found = ImportSheet(month=month.replace(day=1), rate=_number(top[3]) if len(top) > 3 else None)
    for index, text in enumerate(heading):
        if text in COSTS and index < len(top):
            usd = _number(top[index])
            if usd:
                kind, basis = COSTS[text]
                found.costs[kind] = (usd.quantize(CENT, rounding=ROUND_HALF_UP), basis)

    # The ГТД list: its headings in row 3 («Сбор», «Пошлина»…), its numbers in the column before «Сбор».
    gtd_heading = [_text(value).lower() for value in rows[2]]
    gtd_columns = {GTD_COSTS[text]: index for index, text in enumerate(gtd_heading) if text in GTD_COSTS}
    number_column = min(gtd_columns.values()) - 1 if gtd_columns else None
    for row_number, row in enumerate(rows[2:], start=3):
        text = _text(row[number_column]) if number_column is not None and number_column < len(row) else ""
        match = GTD.match(text)
        if match:
            day, month_number, year = (int(part) for part in match.groups())
            amounts = {kind: _number(row[index]) or ZERO for kind, index in gtd_columns.items() if index < len(row)}
            found.declarations.append(
                Declaration(
                    text,
                    datetime.date(year, month_number, day),
                    {kind: value for kind, value in amounts.items() if value},
                )
            )
        supplier, code = _text(row[0]), _text(row[2]) if len(row) > 2 else ""
        if _text(row[4] if len(row) > 4 else "").lower() == "итог" and total is not None:
            found.sheet_total = _number(row[total])
        units, usd = _number(row[quantity]) if quantity < len(row) else None, _number(row[amount])
        if supplier and code and units and units > 0 and usd:
            found.lines.append(SheetLine(row_number, supplier, code, _text(row[4]), units, usd,
                                         sheet_unit=_number(row[unit]) if unit is not None else None))  # fmt: skip
    return found


def _suppliers(names: set, user, created: list) -> dict:
    """{sheet name: company}: by name or alias, else by the «Дт-Кт» row of «Импорт» with that short name (added)."""
    from finance_saber.settlements.models import DtKtRow, Section

    known = {}
    for company in Company.objects.filter(is_own=False):
        known.setdefault(normal(company.name), company)
    for alias in CompanyAlias.objects.select_related("company"):
        known.setdefault(normal(alias.name), alias.company)
    rows = {normal(row.short_name): row for row in DtKtRow.objects.filter(section=Section.IMPORT) if row.short_name}
    found = {}
    for name in sorted(names):
        company = known.get(normal(name))
        if company is None:
            row = rows.get(normal(name))
            full = row.name if row else name
            company = known.get(normal(full)) or Company.objects.create(name=full[:255])
            if company.name not in created:
                created.append(company.name)
            if normal(name) != normal(company.name):
                CompanyAlias.objects.get_or_create(name=name[:255], defaults={"company": company, "source": SHEET})
        row = rows.get(normal(name))
        if row is not None and row.company_code is None and row.company_id is None:
            row.company = company  # its receipts are the row's warehouse in «Дт-Кт»
            row.save(update_fields=["company"])
        found[name] = company
    return found


def load(file, month: datetime.date, user=None, dry_run: bool = False) -> ImportSheet:
    """Load the month's imports from the sheet: receipts, landed costs and the ГТД, replacing an earlier load."""
    from finance_saber.reporting.expenses import Rates, month_span

    found = read(file, month)
    start, end = month_span(found.month)
    by_code, by_name = {}, {}
    for material in Material.objects.all():
        if material.report_code:
            by_code.setdefault(material.report_code.strip().lower(), material)
        for name in (material.name, material.report_name):
            if name:
                by_name.setdefault(material_key(name), material)
    for line in found.lines:
        line.material = by_code.get(line.code.lower()) or by_name.get(material_key(line.name))
        if line.material is None:
            found.unknown_materials.append(line)
    rate = found.rate or Rates().on(end)
    dates = [item.date for item in found.declarations if item.date and start <= item.date <= end]
    day = max(dates) if dates else end

    with transaction.atomic():
        old = MaterialReceipt.objects.filter(date__range=(start, end), note=MARK)
        LandedCost.objects.filter(note=MARK, receipts__in=old).delete()
        for receipt in old:
            receipt.moves().delete()
        old.delete()
        suppliers = _suppliers({line.supplier for line in found.lines if line.material}, user, found.created_suppliers)
        groups = defaultdict(lambda: defaultdict(lambda: [ZERO, ZERO]))  # supplier: material: quantity, USD
        for line in found.lines:
            if line.material:
                groups[line.supplier][line.material][0] += line.quantity
                groups[line.supplier][line.material][1] += line.usd
        for supplier, materials in groups.items():
            receipt = MaterialReceipt.objects.create(
                date=day, supplier=suppliers[supplier], number=NUMBER.format(supplier=supplier[:20], month=found.month),
                currency="USD", rate=rate, note=MARK, created_by=user,
            )  # fmt: skip
            for material, (quantity, usd) in materials.items():
                usd = usd.quantize(CENT, rounding=ROUND_HALF_UP)
                MaterialReceiptLine.objects.create(
                    receipt=receipt, material=material, quantity=quantity, currency_amount=usd,
                    amount=(usd * rate).quantize(CENT, rounding=ROUND_HALF_UP) if rate else ZERO, vat_rate=ZERO,
                )  # fmt: skip
            receipt.rebuild_moves(before_opening=False)  # what the opening count already holds isn't stock again
            found.receipts.append(receipt)
        if found.receipts:
            # A kind counted from «Оборот» (LandedRule: import transport, certificates) isn't loaded again.
            counted = set(LandedRule.objects.filter(is_active=True).values_list("kind", flat=True))
            found.from_turnover = sorted(kind for kind in found.costs if kind in counted)
            for kind, (usd, basis) in found.costs.items():
                if kind in counted:
                    continue
                cost = LandedCost.objects.create(date=day, kind=kind, amount=usd, currency="USD", rate=rate,
                                                 basis=basis, note=MARK, created_by=user)  # fmt: skip
                cost.receipts.set(found.receipts)
            for item in found.declarations:
                for kind, amount in item.amounts.items():
                    cost = LandedCost.objects.create(
                        date=item.date or day, kind=kind, amount=amount, currency="UZS", rate=rate,  # USD as the sheet
                        basis=LandedCost.Basis.VALUE,
                        gtd_number=item.number, gtd_date=item.date, note=MARK, created_by=user,
                    )  # fmt: skip
                    cost.receipts.set(found.receipts)
        if dry_run:
            transaction.set_rollback(True)
        else:
            found.saved = True
    return found
