"""The balance sheet (Form №1), in USD: at a month's end — and on any day of a month not closed yet — from what the
system keeps, laid out as the workbook's «Баланс» sheet and compared with it line by line.

Where each line comes from (``LINES``):

* **Stock** (150, 180): «Остатки в USD» (stock_zone) — materials and finished goods at the month's weighted average,
  as «Зона сборки» BD171 / BD48. On a day: the units in stock that day at the month's average price.
* **Receivables and payables** (250/630, 260/640): «Дт-Кт» — each row's closing: a debit balance is an asset, a credit
  one a liability. Raw material suppliers (import and local) go to 260 / 640, the group and the other rows to 250 /
  630, as the workbook takes «ДтКт-Сырье» and «Дт-Кт Внутр.Гр.». On a day: the month's opening plus what the system
  moved up to the day (the month's typed or loaded entries count at its end).
* **Cash** (340–380): the cash desks and the bank in «Фин оборот» at the day's end, UZS at the day's rate — the
  workbook's «д-сред»: 340 the cash desk (UZS and USD), 360 the bank account, 370 the currency accounts, 380 the card.
* **Typed by finance** (``BalanceInput``): what the system has no records of — the fixed assets' additions and
  depreciation (the workbook's «ОС»), the charter capital, spare parts, goods in transit, loans… A balance typed for
  a month stands for the following months until typed again; depreciation and additions are the month's own.
* **650 «Задолженность учредителям»** balances the sheet: assets less capital and the other liabilities. The workbook
  carries it from «ОФР» (the month's profit less what was paid out); its change is the month's result.

A closed month (``BalanceClose``) keeps its figures as they were; the next month opens with them.
"""

import datetime
from dataclasses import dataclass, field
from decimal import Decimal

from .expenses import Rates, month_span

ZERO = Decimal(0)
CENT = Decimal("0.01")
TOLERANCE = Decimal(1)  # USD: the workbook's rounding is not a difference

# (code, label, source): a source is a function name below, "input" (typed, carried forward), "flow" (typed, the
# month's own), a tuple of codes (their sum), or None (a heading).
ASSETS = [
    (None, "I. ВНЕОБОРОТНЫЕ АКТИВЫ", None),
    ("100", "Основные средства (остаточная стоимость на начало месяца)", "fixed_start"),
    ("105", "Поступление основных средств за месяц", "flow"),
    ("106", "Выбытие основных средств за месяц", "flow"),
    ("110", "Сумма износа (амортизация за месяц)", "flow"),
    ("120", "Остаточная (балансовая) стоимость", "fixed_end"),
    ("130", "Итого по разделу I", ("120",)),
    (None, "II. ТЕКУЩИЕ АКТИВЫ", None),
    ("140", "Товарно-материальные запасы, всего", ("150", "160", "170", "180", "190", "200", "210")),
    ("150", "Производственные запасы (сырьё и упаковка)", "stock_materials"),
    ("160", "Сырьё: масло и запчасти", "input"),
    ("170", "Незавершенное производство", "input"),
    ("180", "Готовая продукция", "stock_goods"),
    ("190", "Товары в пути", "input"),
    ("200", "Расходы будущих периодов", "input"),
    ("210", "Отсроченные расходы", "input"),
    ("220", "Дебиторы, всего", ("230", "250", "260", "290", "320")),
    ("230", "Задолженность покупателей и заказчиков", "input"),
    ("250", "Задолженность внутри группы и прочие дебиторы («Дт-Кт Внутр.Гр.»)", "group_debit"),
    ("260", "Авансы, выданные поставщикам сырья («ДтКт-Сырье»)", "suppliers_debit"),
    ("290", "Авансовые платежи по налогам и сборам", "input"),
    ("320", "Прочие дебиторские задолженности", "input"),
    ("330", "Денежные средства, всего", ("340", "350", "360", "370", "380", "390", "400", "410")),
    ("340", "Денежные средства в кассе", "cash_desk"),
    ("350", "Денежные средства в большой кассе", "input"),
    ("360", "Денежные средства на расчётном счёте", "bank"),
    ("370", "Денежные средства на валютных счетах", "bank_currency"),
    ("380", "Денежные средства на корпоративной карте", "card"),
    ("390", "Прочие денежные средства и эквиваленты", "input"),
    ("400", "Краткосрочные инвестиции", "input"),
    ("410", "Прочие текущие активы", "input"),
    ("420", "Итого по разделу II", ("140", "220", "330")),
    ("430", "ВСЕГО ПО АКТИВУ БАЛАНСА", ("130", "420")),
]
LIABILITIES = [
    (None, "I. ИСТОЧНИКИ СОБСТВЕННЫХ СРЕДСТВ", None),
    ("440", "Уставный капитал", "input"),
    ("450", "Добавленный капитал", "input"),
    ("460", "Резервный капитал", "input"),
    ("470", "Целевые поступления", "input"),
    ("480", "Итого по разделу I", ("440", "450", "460", "470")),
    (None, "II. ОБЯЗАТЕЛЬСТВА", None),
    ("490", "Долгосрочные обязательства, всего", "input"),
    ("600", "Текущие обязательства, всего", ("630", "640", "650", "670", "690", "700", "730")),
    ("630", "Задолженность внутри группы и прочие кредиторы («Дт-Кт Внутр.Гр.»)", "group_credit"),
    ("640", "Задолженность поставщикам сырья («ДтКт-Сырье»)", "suppliers_credit"),
    ("650", "Задолженность учредителям (балансирующая статья)", "balancing"),
    ("670", "Задолженность по платежам в бюджет", "input"),
    ("690", "Задолженность по оплате труда", "input"),
    ("700", "Краткосрочные кредиты и займы", "input"),
    ("730", "Прочие кредиторские задолженности", "input"),
    ("740", "Итого по разделу II", ("490", "600")),
    ("750", "ВСЕГО ПО ПАССИВУ БАЛАНСА", ("480", "740")),
]
TYPED = {code for code, _label, source in ASSETS + LIABILITIES if source in ("input", "flow")}
FLOWS = {code for code, _label, source in ASSETS + LIABILITIES if source == "flow"}
FIXED_START = "100"  # typed for the first month only: the fixed assets' residual value at its start
WHERE = {
    "fixed_start": "реестр «ОС»: остаток на начало; без реестра — 120 прошлого месяца",
    "fixed_end": "100 + 105 − 106 − 110",
    "stock_materials": "«Остатки в USD»: сырьё на конец",
    "stock_goods": "«Остатки в USD»: готовая продукция на конец",
    "group_debit": "«Дт-Кт»: группа и прочие, дебетовые сальдо",
    "suppliers_debit": "«Дт-Кт»: поставщики сырья, дебетовые сальдо",
    "group_credit": "«Дт-Кт»: группа и прочие, кредитовые сальдо",
    "suppliers_credit": "«Дт-Кт»: поставщики сырья, кредитовые сальдо",
    "cash_desk": "Касса БОН: UZS и USD",
    "bank": "Банк: расчётный счёт и блок на конвертацию",
    "bank_currency": "Банк: валютные счета",
    "card": "Касса БОН: пластиковая карта",
    "balancing": "актив минус капитал и прочие обязательства",
    "input": "вводит финансист",
    "flow": "вводит финансист за месяц",
}


@dataclass
class Item:
    code: str | None
    label: str
    source: object
    end: Decimal = ZERO
    start: Decimal = ZERO
    workbook_end: Decimal | None = None
    workbook_start: Decimal | None = None
    register: bool = False  # from the month's «ОС» register (lines 100–110)
    url: str = ""  # the page the figure comes from (``LINKS``)

    @property
    def heading(self) -> bool:
        return self.code is None

    @property
    def total(self) -> bool:
        return isinstance(self.source, tuple)

    @property
    def typed(self) -> bool:
        return not self.register and (self.source in ("input", "flow") or self.code == FIXED_START)

    @property
    def change(self) -> Decimal:
        return self.end - self.start

    @property
    def difference(self) -> Decimal | None:
        if self.workbook_end is None:
            return None
        value = self.end - self.workbook_end
        return value if abs(value) >= TOLERANCE else ZERO

    @property
    def where(self) -> str:
        return WHERE.get(self.source, "") if isinstance(self.source, str) else " + ".join(self.source or ())


@dataclass
class Sheet:
    day: datetime.date  # the balance is at this day's end
    month: datetime.date
    is_month_end: bool
    assets: list
    liabilities: list
    closed: object = None  # BalanceClose, when the month is closed
    previous_closed: bool = False
    rate: Decimal | None = None
    notes: list = field(default_factory=list)
    fixed_assets: list = field(default_factory=list)  # the month's «ОС» register (FixedAssetLine)

    @property
    def fixed_start_difference(self) -> Decimal | None:
        """The register's start less the previous month's line 120, when they differ: the two should agree."""
        if not self.fixed_assets:
            return None
        items = self.items
        value = items["100"].end - items["120"].start
        return value if abs(value) >= TOLERANCE else None

    @property
    def items(self) -> dict:
        return {item.code: item for item in self.assets + self.liabilities if item.code}

    @property
    def balanced(self) -> bool:
        items = self.items
        return abs(items["430"].end - items["750"].end) < CENT

    @property
    def has_workbook(self) -> bool:
        return any(item.workbook_end is not None for item in self.assets + self.liabilities)


def first_of(day: datetime.date) -> datetime.date:
    return day.replace(day=1)


def previous_month(month: datetime.date) -> datetime.date:
    return (month - datetime.timedelta(days=1)).replace(day=1)


def typed(month: datetime.date) -> dict:
    """{code: amount} typed for ``month``: a balance typed before stands until typed again; a flow is the month's
    own."""
    from .models import BalanceInput

    found = {}
    for entry in BalanceInput.objects.filter(month__lte=month).order_by("month"):
        if entry.code in FLOWS or entry.code == FIXED_START:
            if entry.month == month:
                found[entry.code] = entry.amount
        else:
            found[entry.code] = entry.amount
    return found


class Figures:
    """The system's figures at a day's end."""

    def __init__(self, day: datetime.date):
        self.day = day
        self.month = first_of(day)
        self.month_end = month_span(self.month)[1]
        self.rate = Rates().on(day)
        self._stock = self._dtkt = self._cash = None

    # Stock ---------------------------------------------------------------------------------------------------
    def stock(self):
        if self._stock is None:
            from finance_saber.production.models import material_stock, product_stock

            from . import stock_zone

            zone = stock_zone.build(self.month)
            if self.day >= self.month_end:
                goods = sum((line.closing.usd for line in zone.goods.lines), ZERO)
                materials = sum((line.closing.usd for line in zone.materials.lines), ZERO)
            else:  # the units in stock that day, at the month's average price
                product_units, material_units = product_stock(self.day), material_stock(self.day)
                goods = sum((product_units.get(line.item.pk, ZERO) * line.price for line in zone.goods.lines), ZERO)
                materials = sum(
                    (material_units.get(line.item.pk, ZERO) * line.price for line in zone.materials.lines
                     if line.item.kind != line.item.Kind.SERVICE), ZERO,
                )  # fmt: skip
            self._stock = (materials, goods)
        return self._stock

    def stock_materials(self):
        return self.stock()[0]

    def stock_goods(self):
        return self.stock()[1]

    # «Дт-Кт» -------------------------------------------------------------------------------------------------
    def dtkt(self):
        if self._dtkt is None:
            from finance_saber.settlements import dtkt
            from finance_saber.settlements.models import SUPPLIER_SECTIONS

            if self.day >= self.month_end:
                lines = dtkt.build(self.month).lines
            else:
                lines = dtkt.on_day(self.day)
            sums = {"group_debit": ZERO, "group_credit": ZERO, "suppliers_debit": ZERO, "suppliers_credit": ZERO}
            for line in lines:
                if not line.counted:
                    continue
                side = "suppliers" if line.row.section in SUPPLIER_SECTIONS else "group"
                closing = line.closing
                if closing > 0:
                    sums[f"{side}_debit"] += closing
                elif closing < 0:
                    sums[f"{side}_credit"] -= closing
            self._dtkt = sums
        return self._dtkt

    def group_debit(self):
        return self.dtkt()["group_debit"]

    def group_credit(self):
        return self.dtkt()["group_credit"]

    def suppliers_debit(self):
        return self.dtkt()["suppliers_debit"]

    def suppliers_credit(self):
        return self.dtkt()["suppliers_credit"]

    # Cash ----------------------------------------------------------------------------------------------------
    def cash(self):
        if self._cash is None:
            from finance_saber.cashbook.ledger import balances
            from finance_saber.cashbook.models import ACCOUNT_CURRENCY, Operation

            amounts = balances(Operation.objects.filter(desk__in_fin_turnover=True, date__lte=self.day))
            usd = {}
            for account, amount in amounts.items():
                currency = ACCOUNT_CURRENCY.get(account, "UZS")
                if currency == "USD":
                    usd[account] = amount
                elif currency == "UZS":
                    usd[account] = amount / self.rate if self.rate else ZERO
                else:  # roubles: no rate kept
                    usd[account] = ZERO
            self._cash = usd
        return self._cash

    def cash_desk(self):
        cash = self.cash()
        return cash.get("cash_uzs", ZERO) + cash.get("cash_usd", ZERO)

    def bank(self):
        cash = self.cash()
        return cash.get("bank", ZERO) + cash.get("bank_block", ZERO)

    def bank_currency(self):
        cash = self.cash()
        return cash.get("bank_usd", ZERO) + cash.get("bank_exp", ZERO) + cash.get("bank_rub", ZERO)

    def card(self):
        return self.cash().get("card", ZERO)


def _closed(month):
    from .models import BalanceClose

    return BalanceClose.objects.filter(month=month).first()


FIXED = ("100", "105", "106", "110")


def fixed_assets(month: datetime.date) -> dict | None:
    """{100: at the start, 105: came in, 106: went out, 110: depreciation} of the month's «ОС» register (loaded
    from the workbook), or None when it has none."""
    from django.db.models import Sum

    from .models import FixedAssetLine

    lines = FixedAssetLine.objects.filter(month=month)
    if not lines.exists():
        return None
    sums = lines.aggregate(opening=Sum("opening"), added=Sum("added"), disposed=Sum("disposed"),
                           depreciation=Sum("depreciation"))  # fmt: skip
    return {"100": sums["opening"] or ZERO, "105": sums["added"] or ZERO, "106": sums["disposed"] or ZERO,
            "110": sums["depreciation"] or ZERO}  # fmt: skip


def _fixed_end(month: datetime.date, depth: int = 0) -> Decimal:
    """The fixed assets' residual value at a month's end: the closed figure, the «ОС» register's, or start +
    additions − disposals − depreciation as typed."""
    closed = _closed(month)
    if closed is not None:
        return Decimal(closed.figures.get("120", "0"))
    values = fixed_assets(month) or typed(month)
    start = values["100"] if "100" in values and fixed_assets(month) else _fixed_start(month, values, depth)
    return start + values.get("105", ZERO) - values.get("106", ZERO) - values.get("110", ZERO)


def _fixed_start(month: datetime.date, values: dict, depth: int = 0) -> Decimal:
    if FIXED_START in values:
        return values[FIXED_START]
    from .models import BalanceInput

    previous = previous_month(month)
    from .models import FixedAssetLine

    earliest = BalanceInput.objects.filter(code__in=FIXED).order_by("month").first()
    register = FixedAssetLine.objects.order_by("month").first()
    if register is not None and (earliest is None or register.month < earliest.month):
        earliest = register
    if earliest is None or previous < earliest.month or depth > 120:
        return ZERO
    return _fixed_end(previous, depth + 1)


def compute(day: datetime.date) -> dict:
    """{code: USD} at the end of ``day``, from the system and what finance typed (not the closed figures)."""
    month = first_of(day)
    figures = Figures(day)
    values = typed(month)
    register = fixed_assets(month)
    if register is not None:  # the «ОС» register of the month: lines 100–110 are its sums
        values = {**values, **register}
    result = {}
    for code, _label, source in ASSETS + LIABILITIES:
        if code is None or isinstance(source, tuple) or source == "balancing":
            continue
        if source in ("input", "flow"):
            result[code] = values.get(code, ZERO)
        elif source == "fixed_start":
            result[code] = values["100"] if register is not None else _fixed_start(month, values)
        elif source == "fixed_end":
            result[code] = (result["100"] + values.get("105", ZERO) - values.get("106", ZERO)
                            - values.get("110", ZERO))  # fmt: skip
        else:
            result[code] = getattr(figures, source)()
    _totals(result, balancing=True)
    return result


def _totals(result: dict, balancing: bool):
    def total(codes):
        return sum((result.get(code, ZERO) for code in codes), ZERO)

    for code, _label, source in ASSETS:
        if isinstance(source, tuple):
            result[code] = total(source)
    if balancing:  # 650: what makes the sheet balance
        result["650"] = ZERO
        for code, _label, source in LIABILITIES:
            if isinstance(source, tuple):
                result[code] = total(source)
        result["650"] = result["430"] - result["750"]
    for code, _label, source in LIABILITIES:
        if isinstance(source, tuple):
            result[code] = total(source)


def figures_at(day: datetime.date) -> dict:
    """{code: USD} at the end of ``day``: a closed month's end as closed, else worked out."""
    month = first_of(day)
    if day >= month_span(month)[1]:
        closed = _closed(month)
        if closed is not None:
            return {code: Decimal(value) for code, value in closed.figures.items()}
    return compute(day)


# Where a line's figure can be seen in full: (url name, url kwargs, query) — the month (and the day) are added.
LINKS = {
    "100": ("reporting:fixed_assets", {}, ""),
    "105": ("reporting:fixed_assets", {}, ""),
    "106": ("reporting:fixed_assets", {}, ""),
    "110": ("reporting:fixed_assets", {}, ""),
    "120": ("reporting:fixed_assets", {}, ""),
    "150": ("reporting:stock_zone", {}, "#sz-materials"),
    "180": ("reporting:stock_zone", {}, "#sz-products"),
    "250": ("settlements:dtkt", {}, ""),
    "260": ("settlements:dtkt", {}, ""),
    "630": ("settlements:dtkt", {}, ""),
    "640": ("settlements:dtkt", {}, ""),
    "340": ("cashbook:operations", {"desk": "bon"}, ""),
    "380": ("cashbook:operations", {"desk": "bon"}, "card"),
    "360": ("cashbook:operations", {"desk": "bank"}, ""),
    "370": ("cashbook:operations", {"desk": "bank"}, ""),
    "650": ("reporting:profit_and_loss", {}, ""),
}


def _link(code: str, month: datetime.date, day: datetime.date) -> str:
    """The page behind a line's figure for the month: a register, a report, or the cash book up to the day."""
    from urllib.parse import urlencode

    from django.urls import NoReverseMatch, reverse

    if code not in LINKS:
        return ""
    name, kwargs, extra = LINKS[code]
    try:
        url = reverse(name, kwargs=kwargs)
    except NoReverseMatch:  # a cash desk not set up
        return ""
    if name == "cashbook:operations":  # the month's operations up to the day, of the one account where it is one
        query = {"date_from": month.isoformat(), "date_to": day.isoformat()}
        if extra:
            query["account"] = extra
        return f"{url}?{urlencode(query)}"
    return f"{url}?month={month:%Y-%m}{extra}"


def build(day: datetime.date) -> Sheet:
    """The balance sheet at the end of ``day``, opening with the previous month's end, beside the workbook's."""
    from .models import BalanceWorkbook

    month = first_of(day)
    month_end = month_span(month)[1]
    is_month_end = day >= month_end
    day = min(day, month_end)
    end = figures_at(day)
    previous_end = month - datetime.timedelta(days=1)
    start = figures_at(previous_end)
    workbook = {line.code: line for line in BalanceWorkbook.objects.filter(form="balance", month=month)}

    def items(rows):
        found = []
        for code, label, source in rows:
            item = Item(code, label, source)
            if code is not None:
                item.end, item.start = end.get(code, ZERO), start.get(code, ZERO)
                item.url = _link(code, month, day)
                line = workbook.get(code)
                if line is not None and is_month_end:
                    item.workbook_end, item.workbook_start = line.end, line.start
            found.append(item)
        return found

    sheet = Sheet(day=day, month=month, is_month_end=is_month_end, assets=items(ASSETS), liabilities=items(LIABILITIES),
                  closed=_closed(month) if is_month_end else None, previous_closed=_closed(previous_month(month)) is
                  not None, rate=Rates().on(day))  # fmt: skip
    from .models import FixedAssetLine

    sheet.fixed_assets = list(FixedAssetLine.objects.filter(month=month))
    if sheet.fixed_assets:
        for item in sheet.assets:
            if item.code in FIXED:
                item.register = True
    return sheet


def close(month: datetime.date, user=None, note: str = ""):
    """Close a month: keep its balance sheet (and P&L) as they stand now, and close the period up to its last day —
    nothing of the month can be added, changed or deleted afterwards (production/periods.py)."""
    from finance_saber.production import periods
    from finance_saber.production.models import ClosedPeriod

    from .models import BalanceClose

    month_end = month_span(month)[1]
    if not BalanceClose.objects.filter(month=month).exists():  # closed already (the workbook's opening): kept
        figures = compute(month_end)
        BalanceClose.objects.create(
            month=month, figures={code: str(value.quantize(CENT)) for code, value in figures.items()}, closed_by=user
        )
    until = periods.closed_until()
    if until is None or until < month_end:
        note = (note or "Баланс: месяц закрыт")[:255]
        ClosedPeriod.objects.create(closed_until=month_end, note=note, created_by=user)


def locked(month: datetime.date) -> bool:
    """Whether the month's records can't change (the period is closed up to its last day)."""
    from finance_saber.production import periods

    return periods.is_closed(month_span(month)[1])


def reopen(month: datetime.date, user=None, note: str = ""):
    """Reopen a month and every month after it: their balance sheets follow the documents again, and the period
    opens from the month's first day."""
    from finance_saber.production import periods
    from finance_saber.production.models import ClosedPeriod

    from .models import BalanceClose

    BalanceClose.objects.filter(month__gte=month).delete()
    until = periods.closed_until()
    if until is not None and until >= month:
        ClosedPeriod.objects.create(closed_until=month - datetime.timedelta(days=1), note=note[:255],
                                    created_by=user)  # fmt: skip


class BalanceWorkbookError(ValueError):
    pass


def load_workbook(file, month: datetime.date) -> int:
    """Keep the workbook's «Баланс» for ``month`` (its codes, start and end), to compare with. Returns the lines
    read."""
    import openpyxl
    from django.db import transaction

    from finance_saber.production import periods

    from .models import BalanceWorkbook

    periods.check(month)  # a closed month keeps the workbook it was closed with (bulk_create sends no signals)
    try:
        book = openpyxl.load_workbook(file, read_only=True, data_only=True)
    except Exception as error:  # not a readable .xlsx
        raise BalanceWorkbookError("The file is not a readable .xlsx workbook.") from error
    name = next((title for title in book.sheetnames if title.strip().casefold() == "баланс"), None)
    if name is None:
        raise BalanceWorkbookError("The workbook has no «Баланс» sheet.")
    found = {}
    for row in book[name].iter_rows(values_only=True):
        if len(row) < 5:
            continue
        code = str(row[2]).strip() if row[2] is not None else ""
        if not code.isdigit():
            continue
        start, finish = (_number(value) for value in row[3:5])
        if code not in found:  # the first table only (assets and liabilities)
            found[code] = (start, finish)
    if not found:
        raise BalanceWorkbookError("No balance lines found on «Баланс».")
    from . import pnl

    with transaction.atomic():
        BalanceWorkbook.objects.filter(form="balance", month=month).delete()
        BalanceWorkbook.objects.bulk_create(
            BalanceWorkbook(form="balance", month=month, code=code, start=start, end=finish)
            for code, (start, finish) in found.items()
        )
        pnl.load_workbook(book, month)  # its «ОФР» too, for the P&L
        load_fixed_assets(book, month)  # and its «ОС» register, for lines 100–120
    return len(found)


def _number(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value)).quantize(CENT)
    except Exception:
        return None


def load_fixed_assets(book, month: datetime.date) -> int:
    """Keep the workbook's «ОС» register for ``month``: each asset's start, what came in and went out, its
    depreciation (its first table: name D, unit E, start F/G/H, came in I/J/K, went out L/N, depreciation O)."""
    from finance_saber.production import periods

    from .models import FixedAssetLine

    periods.check(month)
    name = next((title for title in book.sheetnames if title.strip().casefold() == "ос"), None)
    if name is None:
        return 0

    def number(value):
        return Decimal(str(value)).quantize(Decimal("0.0001")) if isinstance(value, (int, float)) else ZERO

    def price(value):
        return Decimal(str(value)).quantize(Decimal("0.000001")) if isinstance(value, (int, float)) else ZERO

    lines = []
    for index, row in enumerate(book[name].iter_rows(min_row=4, values_only=True), start=4):
        title = str(row[3]).strip() if len(row) > 3 and row[3] is not None else ""
        if title.casefold().startswith("наименование"):  # the second table starts
            break
        if not title:
            continue
        line = FixedAssetLine(
            month=month, position=index, name=title[:255], unit=str(row[4] or "")[:20],
            opening_quantity=number(row[5]), opening_price=price(row[6]), opening=number(row[7]).quantize(CENT),
            added_quantity=number(row[8]), added_price=price(row[9]), added=number(row[10]).quantize(CENT),
            disposed_quantity=number(row[11]), disposed=number(row[13]).quantize(CENT),
            sheet_depreciation=number(row[14]).quantize(CENT),
        )  # fmt: skip
        if line.opening or line.added or line.disposed or line.depreciation:
            lines.append(line)
    # A reload keeps, by the asset's name, the «Дт-Кт» row it was paid from and its depreciation settings — this
    # month's or the last ones set — and works its depreciation out from them.
    kept = {}
    for item in FixedAssetLine.objects.filter(month__lte=month).order_by("month", "pk"):
        settings = kept.setdefault(item.name, {})
        for name in ("paid_from_id", "cost", "useful_life"):
            if getattr(item, name) is not None:
                settings[name] = getattr(item, name)
    for line in lines:
        for name, value in kept.get(line.name, {}).items():
            setattr(line, name, value)
        line.work_out_depreciation()
    FixedAssetLine.objects.filter(month=month).delete()
    FixedAssetLine.objects.bulk_create(lines)
    return len(lines)
