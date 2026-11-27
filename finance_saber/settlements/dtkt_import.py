"""Loading a month of «Дт-Кт» from the workbook: its «ДтКт-Сырье» and «Дт-Кт Внутр.Гр.» sheets.

Each firm's row on the sheets becomes (or updates) a DtKtRow: its opening balance at the start of the
month, and the month's entries besides money (warehouse, services, VAT offset, other, the exchange
difference). The month becomes where counting starts.

Money isn't loaded: it comes from the cash desks and the bank. A row is tied to its «Оборот» row by its
money (the one whose cash and bank, paid and received, are the sheet's to the cent), else by the
company's name; the money the sheet has and the system has are compared and differences listed.

The warehouse is the system's when the month's shipments and material receipts give the sheet's figure (to
the cent): then no warehouse entry is stored, and the receipts' VAT is taken off the sheet's «Зачот НДС»
(or «Услуги», where the sheet put it), so later changes of those documents count. Otherwise the sheet's
warehouse is stored and replaces the system's.

The «НДС» row of «Прочие» is the VAT offset account (DtKtRow.collects_vat): its VAT is counted from every other
row's, so only what the sheet's VAT has beyond the other rows' (expenses, sales) is stored.

What a sheet's row adds up to is kept: whatever its debit or credit total has beyond the columns read
counts as «other», so the closing is the sheet's.
"""

import datetime
from dataclasses import dataclass, field
from decimal import Decimal

import openpyxl
from django.db import transaction
from django.utils.translation import gettext as _

from finance_saber.cashbook.company_codes import normal
from finance_saber.cashbook.handbooks import HandbookError
from finance_saber.cashbook.models import Company, CompanyAlias
from finance_saber.reporting import turnover

from . import dtkt
from .models import DtKtEntry, DtKtRow, EntryKind, Section

ZERO = Decimal(0)
CENT = Decimal("0.01")
TOLERANCE = Decimal("0.02")  # a row's money on the sheet and in the system: the same to the cent
SHEETS = ("ДтКт-Сырье", "Дт-Кт Внутр.Гр.")
STARTS = {  # a heading on the sheet opens a section
    "импорт": Section.IMPORT,
    "местный": Section.LOCAL,
    "внутри компании": Section.GROUP,
    "прочие": Section.OTHER,
}
SECTION_ORDER = {section: index for index, (section, _label) in enumerate(Section.choices)}
HEADINGS = {  # the column headings of row 3, each a pair: debit, credit
    "нал": "cash",
    "перечисления": "bank",
    "карта": "bank",
    "склад": EntryKind.WAREHOUSE,
    "услуги": EntryKind.SERVICES,
    "зачот ндс": EntryKind.VAT,
    "зачет ндс": EntryKind.VAT,
    "прочие": EntryKind.OTHER,
}
NOTHING = {EntryKind.WAREHOUSE: [ZERO, ZERO], EntryKind.VAT: [ZERO, ZERO]}  # a linked row's month without documents
VAT_ROW = "ндс"
CUSTOMS_ROW = "угтк"  # the customs account in «Прочие»: «УГТК+СТК»  # the VAT offset account's name in «Прочие»
STORED = (EntryKind.WAREHOUSE, EntryKind.SERVICES, EntryKind.VAT, EntryKind.OTHER)


@dataclass
class SheetRow:
    section: str
    number: int  # the row on the sheet
    name: str
    short_name: str
    opening: Decimal
    debit: dict  # {kind: Decimal}
    credit: dict
    fx: Decimal
    closing: Decimal  # as the sheet has it


@dataclass
class Loaded:
    """A row as loaded, for the report after loading."""

    sheet_row: SheetRow
    row: DtKtRow | None = None
    created: bool = False
    matched_by: str = ""  # money, name, kept, ""
    source_label: str = ""
    warehouse_from_system: bool = False  # the month's receipts and shipments give the sheet's warehouse
    from_customs: list = field(default_factory=list)  # kinds the ГТД in the system give (the customs account)
    money_file: tuple = ()  # (cash debit, cash credit, bank debit, bank credit) on the sheet
    money_system: tuple = ()

    @property
    def money_differs(self) -> bool:
        return any(abs(a - b) >= CENT for a, b in zip(self.money_file, self.money_system, strict=True))


@dataclass
class DtKtImport:
    month: datetime.date | None = None
    loaded: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    saved: bool = False

    @property
    def created(self) -> int:
        return sum(1 for item in self.loaded if item.created)

    @property
    def differences(self) -> list:
        return [item for item in self.loaded if item.money_differs]

    @property
    def unmatched(self) -> list:
        return [item for item in self.loaded if not item.matched_by and any(item.money_file)]


def _number(value) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return ZERO
    return Decimal(str(value))


def _text(value) -> str:
    return " ".join(str(value).split()) if value not in (None, "") else ""


class Grid:
    """A sheet's values, read once: ``value(row, column)``, both from 1."""

    def __init__(self, sheet):
        self.title = sheet.title
        self.rows = [list(row) for row in sheet.iter_rows(values_only=True)]
        self.max_row = len(self.rows)

    def value(self, row, column):
        if not column or row > len(self.rows) or column > len(self.rows[row - 1]):
            return None
        return self.rows[row - 1][column - 1]


def _layout(grid: Grid) -> dict:
    """Where the columns are, from the headings: {"opening": col, "closing": col, "kinds": [(kind, col)], …}."""
    for number in range(1, min(grid.max_row, 10) + 1):
        headings = {}
        for column, value in enumerate(grid.rows[number - 1], start=1):
            if isinstance(value, str):
                headings.setdefault(_text(value).lower(), column)
        if "на начало месяца" not in headings:
            continue
        layout = {"opening": headings["на начало месяца"], "closing": headings.get("на конец месяца"), "kinds": []}
        for text, column in headings.items():
            for heading, kind in HEADINGS.items():
                if text.startswith(heading):
                    layout["kinds"].append((kind, column))
        if "приход на склад" in headings:  # «ДтКт-Сырье»: paid, received, then the exchange difference
            layout["debit"], layout["credit"] = headings["оплата за месяц"], headings["приход на склад"]
            layout["fx"] = layout["credit"] + 1
            layout["in_transit"] = layout["opening"] + 2
        else:  # «Дт-Кт Внутр.Гр.»: «Оборот» debit and credit, then the exchange difference
            layout["debit"] = headings["оборот"]
            layout["credit"], layout["fx"] = layout["debit"] + 1, layout["debit"] + 2
        return layout
    raise HandbookError(_("The sheet «%(sheet)s» has no «На начало месяца» heading.") % {"sheet": grid.title})


def read_sheet(grid: Grid) -> list[SheetRow]:
    """The numbered rows of a «Дт-Кт» sheet, each in the section its heading opened."""
    layout = _layout(grid)
    value = lambda row, column: _number(grid.value(row, column))  # noqa: E731
    found, section = [], None
    for number in range(1, grid.max_row + 1):
        heading = _text(grid.value(number, 3)).lower()
        for word, start in STARTS.items():
            if word in heading:
                section = start
        name = _text(grid.value(number, 4))
        if section is None or not name or name.lower() in {"итого", "наименование"}:
            continue
        if isinstance(grid.value(number, 3), bool) or not isinstance(grid.value(number, 3), (int, float)):
            continue  # not a numbered row
        kinds = ("cash", "bank", *STORED)
        debit, credit = dict.fromkeys(kinds, ZERO), dict.fromkeys(kinds, ZERO)
        for kind, column in layout["kinds"]:
            debit[kind] += value(number, column)
            credit[kind] += value(number, column + 1)
        # What the totals have beyond the columns read: «other», so the row adds up as on the sheet.
        debit[EntryKind.OTHER] += value(number, layout["debit"]) - sum(debit.values(), ZERO)
        credit[EntryKind.OTHER] += value(number, layout["credit"]) - sum(credit.values(), ZERO)
        opening = value(number, layout["opening"]) - value(number, layout["opening"] + 1)
        opening += value(number, layout.get("in_transit"))
        closing = ZERO
        if layout["closing"]:
            closing = value(number, layout["closing"]) - value(number, layout["closing"] + 1)
        short = _text(grid.value(number, layout["kinds"][0][1] - 1)) if layout["kinds"] else ""
        found.append(SheetRow(section, number, name, "" if short.replace(".", "").isdigit() else short, opening,
                              debit, credit, value(number, layout["fx"]), closing))  # fmt: skip
    return found


def sheet_month(grids: dict) -> datetime.date | None:
    """The month the workbook is for: the date at the top of «Дт-Кт Внутр.Гр.» (from «Баланс»)."""
    grid = grids.get(SHEETS[1])
    for row in grid.rows[:2] if grid else []:
        for cell in row:
            if isinstance(cell, datetime.datetime):
                return dtkt.first_of(cell.date())
            if isinstance(cell, datetime.date):
                return dtkt.first_of(cell)
    return None


def _money_sources(month) -> tuple[dict, dict]:
    """({slug: (cash debit, cash credit, bank debit, bank credit)}, {slug: «Оборот» label}) for the month."""
    report = turnover.build(month)
    labels = {row.slug: row.label for _group, rows in report.groups for row in rows}
    sources = {}
    for slug, sides in dtkt.money(report).items():
        figures = (*sides["cash"], *sides["bank"])
        if any(figures):
            sources[slug] = tuple(figure.quantize(CENT) for figure in figures)
    return sources, labels


def _by_name() -> dict:
    """{normal name: company code} for the companies with a code, by their names and aliases."""
    found = {}
    for company in Company.objects.select_related("parent"):
        if company.fin_code is not None:
            found.setdefault(normal(company.name), company.fin_code)
    for alias in CompanyAlias.objects.select_related("company__parent"):
        if alias.company.fin_code is not None:
            found.setdefault(normal(alias.name), alias.company.fin_code)
    return found


def _apply_source(row: DtKtRow, slug: str):
    kind, value = slug.split(":", 1)
    row.company_code, row.line_id = (Decimal(value), None) if kind == "company" else (None, int(value))


def _beyond(vat: list, others: tuple) -> list:
    """The VAT account's [debit, credit] less the other rows' VAT (their credit is its debit), none negative."""
    debit, credit = vat[0] - others[1], vat[1] - others[0]
    if debit < 0:
        debit, credit = ZERO, credit - debit
    if credit < 0:
        debit, credit = debit - credit, ZERO
    return [debit.quantize(CENT), credit.quantize(CENT)]


def _from_system(figures: dict, system: dict) -> bool:
    """Whether the system's warehouse is the sheet's; if so, takes the receipts' VAT off ``figures``."""
    warehouse = system[EntryKind.WAREHOUSE]
    sheet = figures[EntryKind.WAREHOUSE]
    # The sheet nets a customer's returns into its debit; the system keeps them apart: the same if the net is.
    if abs((sheet[0] - sheet[1]) - (warehouse[0] - warehouse[1])) >= TOLERANCE:
        return False
    vat = system[EntryKind.VAT][1].quantize(CENT)
    in_vat = min(vat, figures[EntryKind.VAT][1])
    in_services = vat - in_vat
    if in_services >= TOLERANCE and figures[EntryKind.SERVICES][1] < in_services - TOLERANCE:
        return False  # the sheet has the receipts' VAT nowhere: keep the sheet as it is
    in_services = min(in_services, figures[EntryKind.SERVICES][1])
    figures[EntryKind.VAT][1] -= in_vat
    figures[EntryKind.SERVICES][1] -= in_services
    for kind in (EntryKind.VAT, EntryKind.SERVICES):  # a cent of rounding isn't an entry
        if abs(figures[kind][1]) < TOLERANCE:
            figures[kind][1] = ZERO
    return True


def _settle_vat_accounts(month, sheet_vat: dict, user):
    """The VAT offset row keeps what is beyond the other rows' VAT as «Дт-Кт» now counts them — their documents' VAT
    included, which the sheet may keep elsewhere (a receipt's VAT in «Услуги») — so the row closes as the sheet's."""
    if not sheet_vat:
        return
    others_debit = others_credit = ZERO
    for line in dtkt.build(month).lines:
        if line.counted and not line.row.collects_vat:
            others_debit += line.debit[EntryKind.VAT]
            others_credit += line.credit[EntryKind.VAT]
    for row_pk, vat in sheet_vat.items():
        debit, credit = _beyond(vat, (others_debit, others_credit))
        DtKtEntry.objects.filter(row_id=row_pk, month=month, kind=EntryKind.VAT).delete()
        if debit or credit:
            DtKtEntry.objects.create(row_id=row_pk, month=month, kind=EntryKind.VAT, debit=debit, credit=credit,
                                     note=_("From the workbook"), from_workbook=True, created_by=user)  # fmt: skip


def load(file, month: datetime.date | None = None, user=None, dry_run=False) -> DtKtImport:
    try:
        workbook = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # not a readable .xlsx
        raise HandbookError(_("The file is not a readable .xlsx workbook.")) from error
    try:
        missing = [name for name in SHEETS if name not in workbook.sheetnames]
        if missing:
            raise HandbookError(_("The workbook has no sheet «%(sheet)s».") % {"sheet": missing[0]})
        grids = {name: Grid(workbook[name]) for name in SHEETS}
    finally:
        workbook.close()
    result = DtKtImport(month=dtkt.first_of(month) if month else sheet_month(grids))
    if result.month is None:
        raise HandbookError(_("Choose the month the workbook is for."))
    sheet_rows = [row for name in SHEETS for row in read_sheet(grids[name])]
    sources, labels = _money_sources(result.month)
    docs = dtkt.documents(result.month)
    customs = dtkt.landed_costs(result.month).get(dtkt.CUSTOMS, {})
    names = _by_name()
    existing = {(row.section, normal(row.name)): row for row in DtKtRow.objects.all()}
    accounts = {key for key, row in existing.items() if row.collects_vat} | {(Section.OTHER, VAT_ROW)}
    others = [row for row in sheet_rows if (row.section, normal(row.name)) not in accounts]
    others_vat = (sum((row.debit[EntryKind.VAT] for row in others), ZERO),
                  sum((row.credit[EntryKind.VAT] for row in others), ZERO))  # fmt: skip
    used = set()

    vat_accounts = {}  # VAT offset row: the sheet's own [debit, credit]
    with transaction.atomic():
        for index, sheet_row in enumerate(sheet_rows):
            figures = tuple(sheet_row.debit[k].quantize(CENT) if i % 2 == 0 else sheet_row.credit[k].quantize(CENT)
                            for i, k in enumerate(("cash", "cash", "bank", "bank")))  # fmt: skip
            item = Loaded(sheet_row, money_file=figures)
            row = existing.get((sheet_row.section, normal(sheet_row.name)))
            if row is None:
                row = DtKtRow(section=sheet_row.section, name=sheet_row.name)
                item.created = True
            if row.source:
                item.matched_by = "kept"
            elif any(figures):
                hits = [
                    slug
                    for slug, money in sources.items()
                    if slug not in used and all(abs(a - b) < TOLERANCE for a, b in zip(money, figures, strict=True))
                ]
                if len(hits) == 1:
                    _apply_source(row, hits[0])
                    item.matched_by = "money"
            if not item.matched_by:
                code = names.get(normal(sheet_row.name)) or (names.get(normal(sheet_row.short_name))
                                                              if sheet_row.short_name else None)  # fmt: skip
                if code is not None and f"company:{code}" not in used:
                    row.company_code, row.line_id = code, None
                    item.matched_by = "name"
            if row.source:
                used.add(row.source)
            row.short_name = row.short_name or sheet_row.short_name
            row.position = SECTION_ORDER[sheet_row.section] * 1000 + index + 1
            row.opening_month, row.opening = result.month, sheet_row.opening.quantize(CENT)
            if (sheet_row.section, normal(sheet_row.name)) in accounts:
                row.collects_vat = True
            if sheet_row.section == Section.OTHER and normal(sheet_row.name).startswith(CUSTOMS_ROW):
                row.collects_customs = True
            row.is_active = True
            row.save()
            item.row = row
            item.source_label = labels.get(row.source, "")
            item.money_system = sources.get(row.source, (ZERO, ZERO, ZERO, ZERO))
            DtKtEntry.objects.filter(row=row, month=result.month).delete()
            figures = {kind: [sheet_row.debit[kind].quantize(CENT), sheet_row.credit[kind].quantize(CENT)]
                       for kind in STORED}  # fmt: skip
            if row.collects_vat:  # the other rows' VAT is counted by itself: keep what is beyond it
                vat_accounts[row.pk] = list(figures[EntryKind.VAT])  # set again once every row is in (below)
                figures[EntryKind.VAT] = _beyond(figures[EntryKind.VAT], others_vat)
            key = dtkt.row_key(row)
            system = docs.get(key, NOTHING) if key is not None else None  # a linked row without documents: zeros
            if system and _from_system(figures, system):
                item.warehouse_from_system = True
            from_customs = set()
            if row.collects_customs:
                for kind in (EntryKind.WAREHOUSE, EntryKind.VAT):
                    usd = customs.get(kind, ZERO)
                    if usd and not figures[kind][0] and abs(figures[kind][1] - usd) < TOLERANCE:
                        from_customs.add(kind)
                item.from_customs = sorted(from_customs)
            for kind in STORED:
                debit, credit = figures[kind]
                if item.warehouse_from_system and kind == EntryKind.WAREHOUSE:
                    continue
                if kind in from_customs:  # the ГТД in the system give the sheet's figure
                    continue
                if debit or credit or kind == EntryKind.WAREHOUSE:  # a warehouse entry, even 0, replaces the system's
                    DtKtEntry.objects.create(
                        row=row, month=result.month, kind=kind, debit=debit, credit=credit,
                        note=_("From the workbook"), from_workbook=True, created_by=user,
                    )  # fmt: skip
            fx = sheet_row.fx.quantize(CENT)
            if fx:
                DtKtEntry.objects.create(row=row, month=result.month, kind=EntryKind.FX,
                                         debit=-fx if fx < 0 else ZERO, credit=fx if fx > 0 else ZERO,
                                         note=_("From the workbook"), from_workbook=True, created_by=user)  # fmt: skip
            result.loaded.append(item)
        _settle_vat_accounts(result.month, vat_accounts, user)
        if dry_run:
            transaction.set_rollback(True)
        else:
            result.saved = True
    return result
