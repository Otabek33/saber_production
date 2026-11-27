"""Prices from the old «БАЛАНС» workbook, sheet «Зона сборки», put where the system keeps them.

The sheet has two blocks, finished goods then materials, each under a header row whose columns read
«Остаток на начало», «Приход.», …, «Остаток н-к» (quantity, price, sum under each). Its «Остаток н-к»
price (the month's closing) becomes:

* a material's «Учётная цена» in USD (Material.price, edited on «Сырьё»), and
* a product's opening cost in USD (Product.opening_cost, on the products' opening balance page),

the prices the stock report, production cost and margin value stock with when no receipt or batch
gives one. Nothing is stored apart: a price that doesn't match here is typed on those pages.
By default only empty prices are filled; ``replace`` overwrites the ones there.

A row is matched to a product by its SmartUp name, its warehouse name or its code («Наименование
Smart up», «Наименование Склад», «Код товара»), against the product's name, sales name and aliases;
to a material by its name, its flavour or article code («К81176» is «5.81176.042»), its E-number, or
the words they share. Names are compared without case, punctuation and doubled spaces.
"""

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction

from finance_saber.production.models import Material, Product, ProductAlias

SHEET = "Зона сборки"
OPENING_HEADER = "Остаток на начало"
CLOSING_HEADER = "Остаток н-к"


class WorkbookError(Exception):
    """The file has no «Зона сборки» sheet this reader understands."""


@dataclass
class Row:
    block: str  # "products" or "materials"
    number: int
    names: list  # SmartUp name, warehouse name, code: the first that matches wins
    unit: str
    quantity: Decimal
    price: Decimal
    usd: Decimal

    @property
    def label(self) -> str:
        return next((name for name in self.names if name), "")


def normal(text) -> str:
    text = str(text or "").lower().replace("ё", "е").replace(",", ".")
    text = re.sub(r"[^\w.]+", " ", text)
    return " ".join(text.split())


def _number(value) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return Decimal(0)
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return Decimal(0)


def read(file) -> list[Row]:
    import openpyxl

    try:
        book = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # a broken or non-Excel file
        raise WorkbookError from error
    if SHEET not in book.sheetnames:
        raise WorkbookError
    rows = list(book[SHEET].iter_rows(max_col=70, values_only=True))
    headers = []
    for index, row in enumerate(rows):
        texts = [str(value).strip() if isinstance(value, str) else "" for value in row]
        if OPENING_HEADER in texts and CLOSING_HEADER in texts and index + 1 < len(rows):
            # The closing's quantity is the last «кол» under the header (the title can sit a column off).
            below = [str(value).strip().lower() if isinstance(value, str) else "" for value in rows[index + 1]]
            quantities = [position for position, text in enumerate(below) if text == "кол"]
            headers.append((index, quantities[-1] if quantities else texts.index(CLOSING_HEADER)))
    if not headers:
        raise WorkbookError
    result = []
    for block_number, (header, closing) in enumerate(headers[:2]):
        block = "products" if block_number == 0 else "materials"
        stop = headers[block_number + 1][0] if block_number + 1 < len(headers) else len(rows)
        for index in range(header + 1, stop):
            row = rows[index]
            if not isinstance(row[0], int | float) or isinstance(row[0], bool):
                continue  # header lines, totals
            # SmartUp name, warehouse name, code; in the materials block column C is the supplier, not a name.
            names = [str(row[3] or "").strip(), str(row[2] or "").strip() if block == "products" else "",
                     str(row[1] or "").strip()]  # fmt: skip
            if not any(names):
                continue
            quantity, price, usd = _number(row[closing]), _number(row[closing + 1]), _number(row[closing + 2])
            if not price and quantity:
                price = usd / quantity
            result.append(
                Row(block=block, number=index + 1, names=names, unit=str(row[4] or "").strip(),
                    quantity=quantity.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP),
                    price=price.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP),
                    usd=usd.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            )  # fmt: skip
    return result


CODE = re.compile(r"\d{4,}")
E_NUMBER = re.compile(r"(?<![a-zа-я])[eе]\s*-?\s*(\d{3})(?!\d)")
# Words that say nothing about which material it is.
NOISE = {"ар", "ароматизатор", "натуралный", "натуральный", "natural", "flavouring", "flavour", "банка", "банки",
         "алюминевые", "для", "пищевой", "краситель", "food", "color", "idacol", "идакол", "a", "f", "dohler",
         "мл", "л", "0.45л", "0.450", "0.45", "450", "with", "other", "flavourings", "type"}  # fmt: skip


def codes(text: str) -> set:
    """Article and flavour codes («К81176», «5.81176.042», «L-256916») and E-numbers («Е330»)."""
    text = str(text or "").lower()
    found = {code for code in CODE.findall(text.replace(".", " "))}
    found |= {f"e{number}" for number in E_NUMBER.findall(text)}
    return found


def words(text: str) -> set:
    return {word for word in normal(text).replace(".", " ").split() if len(word) > 1 and word not in NOISE}


class Matcher:
    """Finds the product or material a workbook row is: by name, by code, or by shared words."""

    def __init__(self):
        self.products, self.materials = {}, {}
        for product in Product.objects.all():
            for name in (product.name, product.sales_name):
                if name:
                    self.products.setdefault(normal(name), product)
        for alias in ProductAlias.objects.select_related("product"):
            self.products.setdefault(normal(alias.name), alias.product)
        self.material_list = list(Material.objects.all())
        self.materials = {normal(material.name): material for material in self.material_list}
        self.material_codes = {material.pk: codes(material.name) for material in self.material_list}
        self.material_words = {material.pk: words(material.name) for material in self.material_list}
        # The workbook's own code and name, kept on each material («Код в отчёте», «Название в отчёте»).
        self.report_codes = {normal(m.report_code): m for m in self.material_list if m.report_code}
        self.report_names = {normal(m.report_name): m for m in self.material_list if m.report_name}

    def find(self, row: Row):
        names = [name for name in row.names if name]
        if row.block == "materials" and (found := self.by_report(row)) is not None:
            return found
        table = self.products if row.block == "products" else self.materials
        for name in names:
            if normal(name) in table:
                return table[normal(name)]
        if row.block == "products":
            return None
        return self.guess(row, names)

    def by_report(self, row: Row):
        """Exactly, by the code and name the workbook uses, as entered on the material."""
        code, name = normal(row.names[2]), normal(row.names[0])
        if code and code in self.report_codes:
            return self.report_codes[code]
        if not code and name and name in self.report_names:
            return self.report_names[name]
        return None

    def guess(self, row: Row, names):
        """No code or name entered for it: by flavour or article code, E-number, or shared words."""
        wanted = set().union(*(codes(name) for name in names))
        if wanted:
            hits = [material for material in self.material_list if self.material_codes[material.pk] & wanted]
            if len(hits) == 1:
                return hits[0]
        # Shared words: two or more, or the row's only word (five letters or more), and no tie.
        # The name's words (the code column only where there is no name: codes aren't words).
        row_words = words(row.names[0] or row.names[1] or row.names[2])
        scored = []
        for material in self.material_list:
            shared = self.material_words[material.pk] & row_words
            single = len(shared) == 1 and len(row_words) == 1 and len(next(iter(shared))) >= 5
            if len(shared) >= 2 or single:
                scored.append(
                    ((len(shared), len(shared) / len(self.material_words[material.pk] | row_words)), material)
                )
        scored.sort(key=lambda pair: pair[0], reverse=True)
        if scored and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            return scored[0][1]
        return None


@dataclass
class Applied:
    set: list = field(default_factory=list)  # (item, price): prices written
    kept: list = field(default_factory=list)  # (item, price there, workbook price): left as they were
    not_found: list = field(default_factory=list)  # [Row] with a price that matches nothing
    twice: list = field(default_factory=list)  # (item, Row): a second row for an item already priced from the file


@transaction.atomic
def apply(rows: list[Row], replace: bool = False) -> Applied:
    """Write the rows' closing prices as materials' «Учётная цена» and products' opening cost (USD)."""
    matcher = Matcher()
    result = Applied()
    chosen: dict = {}  # (block, item id): (item, row) — of two rows for one item, the larger stock wins
    for row in rows:
        if not row.price:
            continue
        item = matcher.find(row)
        if item is None:
            result.not_found.append(row)
            continue
        key = (row.block, item.pk)
        if key in chosen:
            other = chosen[key][1]
            keep, drop = (row, other) if row.quantity.copy_abs() > other.quantity.copy_abs() else (other, row)
            chosen[key] = (item, keep)
            result.twice.append((item, drop))
            continue
        chosen[key] = (item, row)
    for item, row in chosen.values():
        price = row.price.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        if row.block == "products":
            current = item.opening_cost
            if current and not replace:
                result.kept.append((item, current, price))
                continue
            item.opening_cost = price
            item.save(update_fields=["opening_cost"])
        else:
            current = item.price if item.price else None
            if current and not replace:
                result.kept.append((item, f"{current.normalize()} {item.price_currency}", price))
                continue
            item.price, item.price_currency = price, "USD"
            item.save(update_fields=["price", "price_currency"])
        result.set.append((item, price))
    return result
