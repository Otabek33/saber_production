"""«Фин оборот»: the bank's sub-accounts and the months before «Банк» was kept here, loaded from the workbook.

The Asia bank account has, besides the main UZS account («Asia»), four sub-accounts, one sheet each:

* «Азия блок»   — UZS put aside for a conversion (Account.BANK_BLOCK);
* «Азия USD»    — the USD currency account (Account.BANK_USD);
* «Азия экспорт» — export proceeds in USD (Account.BANK_EXPORT);
* «RUBL»        — the RUB currency account (Account.BANK_RUB).

Money goes main account → block («Резервирование…», a transfer) → USD or RUB account (the
conversion: UZS leave the block, the currency arrives; one transfer with both amounts) → the import
supplier (an expense on the currency account). Export proceeds arrive on the export account (income
from the foreign customer) and are sold for UZS onto the main account (a transfer).

The main account's side of a reservation or a sale is usually in «Банк» already, from the bank
statements; that operation is turned into the transfer instead of adding a second one. Rows of the
«Asia» sheet are loaded only for the months before «Банк» starts here (when its first figure is the
opening balance those months add up to, which is then replaced by the workbook's own); the cash
sheets («Касса», «П-касса») are in «Касса БОН» already and are not read.

Each row's «Код» picks the category: a company code (81 and up) is the partner, paid as an import
supplier or paying as an export customer; another code is its report line («Статьи отчётности»).
Rows already loaded are recognised and skipped, so the same workbook can be loaded every month.
"""

import datetime
import json
import re
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from django.db import transaction
from django.db.models import Q

from . import bank
from .company_codes import FIRST_COMPANY_CODE, NOT_COMPANIES
from .models import (
    ACCOUNT_CURRENCY,
    BOOKKEEPING_ARTICLES,
    Account,
    Article,
    ArticleKind,
    CashDesk,
    Category,
    Company,
    Counterparty,
    ExchangeRate,
    Kind,
    Operation,
)

CENT = Decimal("0.01")
MAIN_SHEET = "Asia"
SHEETS = {
    "Азия блок": Account.BANK_BLOCK,
    "Азия USD": Account.BANK_USD,
    "Азия экспорт": Account.BANK_EXPORT,
    "RUBL": Account.BANK_RUB,
}
# Money columns by the account's currency: (in, out, and their USD equivalents where the sheet has them).
COLUMNS = {
    "UZS": ("Сум-приход", "Сум-расход", "USD-приход", "USD-расход"),
    "USD": ("USD-приход", "USD-расход", None, None),
    "RUB": ("Рубл-приход", "Рубл-расход", "USD-приход2", "USD-расход3"),
}
RATE_COLUMNS = ("Курс рубл", "Курс")
TRANSFER_CODES = {Decimal(70), Decimal(71), Decimal(72)}  # конвертация, обмен валюты, переброска
ZERO = Decimal(0)
OPENING_CODE = Decimal(150)
OPENING_ARTICLE = "Начальный остаток"
CONVERSION_ARTICLE = "Конвертация"  # made by migration 0019, with these categories
RESERVE = "Резервирование на конвертацию"
CONVERSION = "Конвертация валюты"
SALE = "Продажа валюты"
EXPORT_INCOME = "Денежные поступления от экспорта"
IMPORT_SUPPLIERS = "Импорт поставщики"
FROM_WORKBOOK = "Фин оборот"  # article for report lines no category is linked to yet
RESERVATION = re.compile(r"резервирование.*конв", re.IGNORECASE)
SALE_NOTE = re.compile(r"продаж|переброска", re.IGNORECASE)
NOTE_RATE = re.compile(r"по курсу\s*([\d\s]+[.,]?\d*)", re.IGNORECASE)
MATCH_TOLERANCE = Decimal("0.03")  # a conversion's two sides differ by the bank's spread
CONVERSION_DAYS = 5  # the block's side can be booked a few days after the currency arrives
SALE_DAYS = 7  # export currency sold: the UZS reach the main account within a week


class WorkbookError(Exception):
    """The file isn't the «Фин оборот» workbook."""


@dataclass
class Row:
    sheet: str
    number: int
    date: datetime.date
    time: datetime.time | None
    code: Decimal | None
    reference: str
    note: str
    money_in: Decimal | None  # in the account's currency
    money_out: Decimal | None
    usd_in: Decimal | None = None  # the sheet's USD equivalent, where it has one
    usd_out: Decimal | None = None
    rate: Decimal | None = None
    used: bool = False

    @property
    def amount(self) -> Decimal:
        return self.money_in or self.money_out

    @property
    def kind(self) -> str:
        return Kind.INCOME if self.money_in else Kind.EXPENSE


@dataclass
class Workbook:
    rows: dict  # {sheet: [Row]}
    opening: Decimal | None  # the main account's balance before its first row («Код» 150)
    rates: dict = field(default_factory=dict)  # {date: UZS per USD}, the sheet «Курс»


@dataclass
class Result:
    created: Counter = field(default_factory=Counter)  # {sheet or "transfers": count}
    converted: int = 0  # operations in «Банк» turned into the transfer they really were
    duplicates: int = 0
    main_months: list = field(default_factory=list)  # months of «Asia» loaded
    opening_moved: bool = False
    problems: list = field(default_factory=list)  # (sheet, row, text)
    missing_codes: set = field(default_factory=set)  # company codes no company has: filed without a partner
    unknown_codes: set = field(default_factory=set)  # codes that are neither a company nor a report line
    rates: int = 0  # days of «Курс» added or corrected in Финансы › Курсы валют
    learned: object = None  # Learned: «Asia»'s codes put on the main account's bank lines

    @property
    def total(self) -> int:
        return sum(self.created.values())


def _money(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    amount = Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)
    return amount if amount > 0 else None


def _code(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.1"))
    except InvalidOperation:
        return None


def _text(value) -> str:
    return bank._text(value)


def _header(rows) -> tuple[int, dict]:
    for index, row in enumerate(rows[:6]):
        names = {_text(value): position for position, value in enumerate(row) if _text(value)}
        if "Дата" in names and "Код" in names:
            return index, names
    raise WorkbookError


def _sheet_rows(sheet, name: str, currency: str) -> tuple[list[Row], Decimal | None]:
    rows = list(sheet.iter_rows(max_col=24, values_only=True))
    start, names = _header(rows)
    money_in, money_out, usd_in, usd_out = COLUMNS[currency]
    rate_column = next((names[column] for column in RATE_COLUMNS if column in names), None)
    who = next((names[column] for column in names if column.startswith("От Кого") or column.startswith("Откого")), None)
    result, opening = [], None
    for number, row in enumerate(rows[start + 1 :], start=start + 2):

        def cell(column, row=row):
            return row[names[column]] if column in names and names[column] < len(row) else None

        code = _code(cell("Код"))
        date = cell("Дата")
        if code == OPENING_CODE and opening is None and "Сум-остаток" in names:
            opening = _money(cell("Сум-остаток")) or Decimal(0)
        if not isinstance(date, datetime.datetime):
            continue
        entry = Row(
            sheet=name,
            number=number,
            date=date.date(),
            time=next((value for value in row if isinstance(value, datetime.time)), None),
            code=code,
            reference=_text(row[who]) if who is not None else "",
            note=_text(cell("Примечание")),
            money_in=_money(cell(money_in)),
            money_out=_money(cell(money_out)),
            usd_in=_money(cell(usd_in)) if usd_in else None,
            usd_out=_money(cell(usd_out)) if usd_out else None,
            rate=_money(row[rate_column]) if rate_column is not None else None,
        )
        if entry.money_in and entry.money_out:
            entry.money_out = None  # never both on one row; keep the money in
        if entry.money_in or entry.money_out:
            result.append(entry)
    return result, opening


def read(file) -> Workbook:
    import openpyxl

    try:
        book = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # a broken or non-Excel file
        raise WorkbookError from error
    if MAIN_SHEET not in book.sheetnames or not set(SHEETS) & set(book.sheetnames):
        raise WorkbookError
    rows, opening = {}, None
    for name, account in [(MAIN_SHEET, Account.BANK), *SHEETS.items()]:
        if name in book.sheetnames:
            rows[name], sheet_opening = _sheet_rows(book[name], name, ACCOUNT_CURRENCY[account])
            if name == MAIN_SHEET:
                opening = sheet_opening
    dates = [row.date for sheet_rows in rows.values() for row in sheet_rows]
    until = _month_end(max(dates)) if dates else None
    return Workbook(rows=rows, opening=opening, rates=_rates(book, until))


def _month_end(day: datetime.date) -> datetime.date:
    return (day.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)


RATE_SHEET = "Курс"


def _rates(book, until: datetime.date | None = None) -> dict:
    """The sheet «Курс»: the day's UZS per USD from its «Дата» and «Курс» columns, up to ``until``.

    The sheet runs years ahead (its dates are filled in, and «Курс» repeats the last rate or is empty), so only
    the days up to the workbook's month (and today) are taken: later rates are for a person to fill in.
    """
    if RATE_SHEET not in book.sheetnames:
        return {}
    today = datetime.date.today()
    until = min(until, today) if until else today
    date_col = rate_col = None
    rates = {}
    for row in book[RATE_SHEET].iter_rows(max_col=8, values_only=True):
        if rate_col is None:  # the header: «№ | Дата | Курс»
            titles = [str(value or "").strip().lower() for value in row]
            if "курс" in titles and "дата" in titles:
                date_col, rate_col = titles.index("дата"), titles.index("курс")
            continue
        day, rate = row[date_col] if date_col < len(row) else None, row[rate_col] if rate_col < len(row) else None
        if not isinstance(day, datetime.datetime) or isinstance(rate, bool) or not isinstance(rate, int | float):
            continue
        rate = _money(rate)
        if day.date() <= until and rate and rate > 1000:
            rates[day.date()] = rate
    return rates


def load_rates(rates: dict) -> int:
    """The workbook's rates into Финансы › Курсы валют: missing days added, different ones corrected."""
    existing = dict(ExchangeRate.objects.filter(date__in=list(rates)).values_list("date", "rate"))
    changed = 0
    for date, rate in rates.items():
        if existing.get(date) != rate:
            ExchangeRate.objects.update_or_create(date=date, defaults={"rate": rate})
            changed += 1
    return changed


class Loader:
    def __init__(self, desk: CashDesk, user=None):
        self.desk, self.user = desk, user
        self.result = Result()
        self.rates = dict(ExchangeRate.objects.values_list("date", "rate"))
        self.rate_days = sorted(self.rates)
        self.claimed: set[int] = set()  # operations already matched in this run
        self.sources = set(desk.operations.exclude(source="").values_list("source", flat=True))
        self.occurrences = Counter()
        self.companies = {
            company.report_code: company for company in Company.objects.filter(is_own=False, report_code__isnull=False)
        }
        from finance_saber.reporting.models import ReportLine

        self.lines = {line.code: line for line in ReportLine.objects.filter(code__isnull=False)}
        self._categories = {}

    # --- helpers -------------------------------------------------------------------------------

    def day_rate(self, date) -> Decimal | None:
        import bisect

        index = bisect.bisect_right(self.rate_days, date)
        if not self.rate_days:
            return None
        return self.rates[self.rate_days[index - 1 if index else 0]]

    def problem(self, row: Row | None, text: str):
        self.result.problems.append((row.sheet if row else "", row.number if row else "", text))

    def source(self, key: str) -> str | None:
        """A stable key for a created operation; None when it was loaded before."""
        self.occurrences[key] += 1
        count = self.occurrences[key]
        source = f"fin:{key}" if count == 1 else f"fin:{key}#{count}"
        if source in self.sources:
            self.result.duplicates += 1
            return None
        self.sources.add(source)
        return source

    def category(self, article_name: str, name: str, kind: str) -> Category:
        key = (article_name, name)
        if key not in self._categories:
            article, _ = Article.objects.get_or_create(name=article_name, defaults={
                "kind": kind, "position": 900, "in_cash_flow": article_name not in BOOKKEEPING_ARTICLES})  # fmt: skip
            self._categories[key] = Category.objects.get_or_create(article=article, name=name)[0]
        return self._categories[key]

    def counterparty(self, reference: str) -> Counterparty | None:
        parts = Counterparty.parse_reference(reference)
        if not parts["account_number"]:
            return None
        counterparty, _ = Counterparty.objects.get_or_create(reference=reference[:255], defaults=parts)
        return counterparty

    def category_for(self, row: Row) -> tuple[Category, Company | None]:
        code, kind = row.code, row.kind
        if code is not None and code >= FIRST_COMPANY_CODE and code not in NOT_COMPANIES:
            company = self.companies.get(code)
            if company is None:
                self.result.missing_codes.add(code)
            if kind == Kind.INCOME:
                return self.category(EXPORT_INCOME, EXPORT_INCOME, ArticleKind.INCOME), company
            return self.category(IMPORT_SUPPLIERS, IMPORT_SUPPLIERS, ArticleKind.EXPENSE), company
        line = self.lines.get(int(code)) if code is not None else None
        if line is not None:
            for category in Category.objects.filter(report_line=line, is_active=True).select_related("article"):
                if category.article.accepts(kind) and category.article.is_available_on(self.desk):
                    return category, None
            category = self.category(FROM_WORKBOOK, line.name, ArticleKind.BOTH)
            if category.report_line_id is None:
                category.report_line = line
                category.save(update_fields=["report_line"])
            return category, None
        if code is not None:
            self.result.unknown_codes.add(code)
        return bank.unsorted_category(kind), None

    def save(self, operation: Operation):
        operation.full_clean(validate_unique=False)
        operation.save()

    def existing_transfer(self, account, to_account, date, amount, until=None) -> Operation | None:
        found = (
            self.desk.operations.posted()
            .filter(kind=Kind.TRANSFER, account=account, to_account=to_account, amount=amount)
            .filter(date__gte=date, date__lte=until or date)
            .exclude(pk__in=self.claimed)
            .first()
        )
        if found:
            self.claimed.add(found.pk)
        return found

    def transfer(self, row, account, to_account, amount, to_amount, category_name, rate=None, key=None):
        """Create the transfer, unless it is there already. Returns True when created."""
        if self.existing_transfer(account, to_account, row.date, amount):
            self.result.duplicates += 1
            return False
        source = self.source(key or f"{account}>{to_account}:{row.date:%Y%m%d}:{amount}")
        if source is None:
            return False
        self.save(
            Operation(
                desk=self.desk,
                kind=Kind.TRANSFER,
                date=row.date,
                category=self.category(CONVERSION_ARTICLE, category_name, ArticleKind.TRANSFER),
                account=account,
                amount=amount,
                to_account=to_account,
                to_amount=to_amount,
                rate=rate,
                note=row.note[:500],
                counterparty=self.counterparty(row.reference),
                source=source,
                created_by=self.user,
            )
        )
        self.result.created["transfers"] += 1
        return True

    def make_transfer(self, operation: Operation, account, to_account, amount, to_amount, category_name, rate=None):
        """Turn an operation of «Банк» into the transfer it really was."""
        operation.kind = Kind.TRANSFER
        operation.account, operation.to_account = account, to_account
        operation.amount, operation.to_amount = amount, to_amount
        operation.rate = rate
        operation.category = self.category(CONVERSION_ARTICLE, category_name, ArticleKind.TRANSFER)
        operation.partner = None
        self.save(operation)
        self.claimed.add(operation.pk)
        self.result.converted += 1

    # --- the steps -----------------------------------------------------------------------------

    def reservations(self, rows: list[Row], main_legs: set):
        """Block money in: the main account's reservation, as a transfer main → block."""
        for row in rows:
            if not row.money_in:
                continue
            row.used = True
            main_legs.add((row.date, row.money_in, Kind.EXPENSE))
            if self.existing_transfer(Account.BANK, Account.BANK_BLOCK, row.date, row.money_in):
                self.result.duplicates += 1
                continue
            recorded = (
                self.desk.operations.posted()
                .filter(account=Account.BANK, kind=Kind.EXPENSE, date=row.date, amount=row.money_in)
                .filter(note__icontains="Резервирование")
                .exclude(pk__in=self.claimed)
                .first()
            )
            if recorded is not None:
                self.make_transfer(recorded, Account.BANK, Account.BANK_BLOCK, row.money_in, row.money_in, RESERVE)
            else:
                self.transfer(row, Account.BANK, Account.BANK_BLOCK, row.money_in, row.money_in, RESERVE)

    def conversions(self, block: list[Row], currency_rows: dict):
        """Block money out: converted; the currency arrives on the USD or RUB account within a few days.

        The two sides are paired by their value in UZS: the block's sum against the currency at its
        rate (the RUB sheet's own rate; for USD the rate in the bank's note, else the day's rate).
        The bank sometimes books the block's side a few days after the currency arrives.
        """
        candidates = []
        for account, rows in currency_rows.items():
            for row in rows:
                if not row.money_in or row.code not in TRANSFER_CODES:
                    continue
                if ACCOUNT_CURRENCY[account] == "RUB":
                    rate = row.rate
                else:
                    rate = self.note_rate(row.note) or self.day_rate(row.date)
                if rate:
                    candidates.append((account, row, row.money_in * rate))
        for row in block:
            if not row.money_out:
                continue
            row.used = True
            best, best_score = None, None
            for account, candidate, uzs in candidates:
                days = abs((candidate.date - row.date).days)
                if candidate.used or days > CONVERSION_DAYS:
                    continue
                gap = abs(uzs - row.money_out) / row.money_out
                if gap <= MATCH_TOLERANCE and (best_score is None or (days, gap) < best_score):
                    best, best_score = (account, candidate), (days, gap)
            if best is None:
                self.problem(row, "конвертация: не найдено зачисление валюты — строка пропущена")
                continue
            account, candidate = best
            candidate.used = True
            rate = (row.money_out / candidate.money_in).quantize(CENT, rounding=ROUND_HALF_UP)
            self.transfer(row, Account.BANK_BLOCK, account, row.money_out, candidate.money_in, CONVERSION, rate)

    @staticmethod
    def note_rate(note: str) -> Decimal | None:
        match = NOTE_RATE.search(note)
        if not match:
            return None
        try:
            return Decimal(match.group(1).replace(" ", "").replace(",", ".").rstrip(".")) or None
        except InvalidOperation:
            return None

    def sales(self, rows: list[Row], main_rows: list[Row], main_legs: set):
        """Export currency sold: the transfer export account → main account, with the UZS received."""
        for row in rows:
            if not row.money_out or row.code not in TRANSFER_CODES:
                continue
            row.used = True
            usd = row.money_out
            expected = self.note_rate(row.note) or self.day_rate(row.date)
            until = row.date + datetime.timedelta(days=SALE_DAYS)
            # Loaded before: dated the day the UZS arrived, when it was a line of «Банк».
            if self.existing_transfer(Account.BANK_EXPORT, Account.BANK, row.date, usd, until):
                self.result.duplicates += 1
                continue

            def gap(uzs, expected=expected, usd=usd):
                return abs(uzs / usd - expected) / expected if expected else Decimal(1)

            recorded = [
                operation
                for operation in self.desk.operations.posted().filter(
                    account=Account.BANK, kind=Kind.INCOME, date__gte=row.date, date__lte=until
                )
                if operation.pk not in self.claimed
                and (SALE_NOTE.search(operation.note) or operation.category.article.name == EXPORT_INCOME)
                and gap(operation.amount) <= Decimal("0.1")
            ]
            in_sheet = [
                main
                for main in main_rows
                if not main.used
                and main.money_in
                and row.date <= main.date <= until
                and SALE_NOTE.search(main.note)
                and gap(main.money_in) <= Decimal("0.1")
            ]
            if recorded:
                operation = min(recorded, key=lambda operation: (gap(operation.amount), operation.date))
                rate = (operation.amount / usd).quantize(CENT, rounding=ROUND_HALF_UP)
                self.make_transfer(operation, Account.BANK_EXPORT, Account.BANK, usd, operation.amount, SALE, rate)
            elif in_sheet:
                main = min(in_sheet, key=lambda main: (gap(main.money_in), main.date))
                main.used = True
                main_legs.add((main.date, main.money_in, Kind.INCOME))
                rate = (main.money_in / usd).quantize(CENT, rounding=ROUND_HALF_UP)
                self.transfer(row, Account.BANK_EXPORT, Account.BANK, usd, main.money_in, SALE, rate)
            elif expected:
                uzs = (usd * expected).quantize(CENT, rounding=ROUND_HALF_UP)
                self.transfer(row, Account.BANK_EXPORT, Account.BANK, usd, uzs, SALE, expected)
                self.problem(row, f"продажа валюты: сумма в сумах не найдена, взята по курсу {expected}")
            else:
                self.problem(row, "продажа валюты: нет курса — строка пропущена")

    def plain(self, rows: list[Row], account):
        """The other rows of a sub-account: income or expense on it."""
        for row in rows:
            if row.used:
                continue
            if row.code in TRANSFER_CODES:
                self.problem(row, "перевод без второй стороны — строка пропущена, проверьте вручную")
                continue
            source = self.source(f"{account}:{row.date:%Y%m%d}:{row.kind}:{row.amount}")
            if source is None:
                continue
            # Already in the books under another key (the bank statement took it over): the same row.
            recorded = (
                self.desk.operations.posted()
                .filter(account=account, kind=row.kind, date=row.date, amount=row.amount)
                .exclude(pk__in=self.claimed)
                .first()
            )
            if recorded is not None:
                self.claimed.add(recorded.pk)
                self.result.duplicates += 1
                # Its company, where the code is one and the line has none yet (e.g. given a code since).
                company = self.companies.get(row.code) if row.code is not None else None
                own = recorded.counterparty.company_id if recorded.counterparty_id else None
                if company is not None and recorded.partner_id is None and own != company.pk:
                    recorded.partner = company
                    recorded.save(update_fields=["partner", "updated_at"])
                continue
            category, company = self.category_for(row)
            rate = None
            if ACCOUNT_CURRENCY[account] == "RUB":
                rate = row.rate
                usd = row.usd_in or row.usd_out
                if not rate and usd and self.day_rate(row.date):
                    rate = (usd * self.day_rate(row.date) / row.amount).quantize(CENT, rounding=ROUND_HALF_UP)
            self.save(
                Operation(
                    desk=self.desk,
                    kind=row.kind,
                    date=row.date,
                    category=category,
                    account=account,
                    amount=row.amount,
                    rate=rate,
                    note=row.note[:500],
                    counterparty=self.counterparty(row.reference),
                    partner=company,
                    source=source,
                    created_by=self.user,
                )
            )
            self.result.created[row.sheet] += 1

    def main_account(self, workbook: Workbook, rows: list[Row], main_legs: set):
        """«Asia» rows of the months «Банк» has no statement for, as bank statement lines: the months before its first
        statement (with the workbook's opening balance) and any month between with none. A month with statement
        lines is the bank's own and «Asia» only codes them (learn_codes)."""
        from finance_saber.production import periods

        bank_lines = (
            self.desk.operations.posted()
            .filter(account=Account.BANK)
            .exclude(source__startswith="fin:")
            .exclude(source__startswith="correction:")
            .exclude(category__article__name=OPENING_ARTICLE)
        )
        statement_months = set(bank_lines.dates("date", "month"))
        start = min(statement_months, default=None)
        wanted = [row for row in rows if row.date.replace(day=1) not in statement_months]
        if not wanted:
            return
        until = periods.closed_until()
        closed = sorted({row.date.replace(day=1) for row in wanted if until is not None and row.date <= until})
        if closed:
            self.problem(
                None,
                "«Asia» за " + ", ".join(f"{month:%m.%Y}" for month in closed) + f" не загружен: период до "
                f"{until:%d.%m.%Y} закрыт. Администратор открывает его, файл загружается ещё раз, и период "
                f"закрывается снова.",
            )
            wanted = [row for row in wanted if row.date > until]
        earlier = [row for row in wanted if start is None or row.date < start]
        if earlier and len(earlier) == len([row for row in rows if start is None or row.date < start]):
            if not self.opening(workbook, earlier, start):
                wanted = [row for row in wanted if start is not None and row.date >= start]
        elif earlier:  # part of them closed: the opening can't be moved before them
            wanted = [row for row in wanted if start is not None and row.date >= start]
        if not wanted:
            return
        legs = Counter(main_legs)
        kept = []
        for row in wanted:
            leg = (row.date, row.amount, row.kind)
            if legs[leg]:
                legs[leg] -= 1
                continue
            kept.append(row)
        report = bank.record_lines(self.desk, statement_lines(kept), self.user)
        self.result.created[MAIN_SHEET] += report.created
        self.result.duplicates += report.duplicates
        self.result.main_months = sorted({row.date.replace(day=1) for row in wanted})

    def opening(self, workbook: Workbook, earlier: list[Row], start: datetime.date | None) -> bool:
        """The workbook's opening balance before «Asia»'s first month, in place of the one «Банк» started from
        (which has to be what those months add up to). False: they don't agree, the months are not loaded."""
        opening = None
        if start is not None:
            first = (self.desk.operations.posted().filter(account=Account.BANK, date__gte=start)
                     .exclude(source__startswith="fin:").order_by("date").first())  # fmt: skip
            opening = (
                self.desk.operations.posted()
                .filter(
                    account=Account.BANK, kind=Kind.INCOME, date=first.date, category__article__name=OPENING_ARTICLE
                )
                .first()
            )
        net = sum((row.money_in or 0) - (row.money_out or 0) for row in earlier)
        # With no opening balance of its own («Банк» began from its first statement), the workbook's opening and
        # its earlier months are that balance: nothing to check them against.
        if workbook.opening is None or (opening is not None and abs(workbook.opening + net - opening.amount) > 1):
            month = f"{start:%m.%Y}" if start else "—"
            self.problem(
                None,
                f"«Asia» до {month} не загружен: остаток на начало «Банка» не совпадает с файлом "
                f"({workbook.opening} + {net} ≠ {opening.amount if opening else '—'})",
            )
            return False
        first_day = min(row.date for row in earlier).replace(day=1) - datetime.timedelta(days=1)
        category = opening.category if opening is not None else self.category(OPENING_ARTICLE, OPENING_ARTICLE,
                                                                               Kind.INCOME)  # fmt: skip
        if workbook.opening and self.source(f"{Account.BANK}:opening:{first_day:%Y%m%d}"):
            self.save(
                Operation(
                    desk=self.desk,
                    kind=Kind.INCOME,
                    date=first_day,
                    category=category,
                    account=Account.BANK,
                    amount=workbook.opening,
                    note=f"Начальный остаток из «Фин оборот» (вместо {opening.date:%d.%m.%Y})"
                    if opening is not None
                    else "Начальный остаток из «Фин оборот»",
                    source=f"fin:{Account.BANK}:opening:{first_day:%Y%m%d}",
                    created_by=self.user,
                )
            )
        if opening is not None:
            opening.is_cancelled = True
            opening.note = f"{opening.note} — заменён остатком из «Фин оборот»"[:500]
            opening.save(update_fields=["is_cancelled", "note", "updated_at"])
        self.result.opening_moved = True
        return True


def statement_lines(rows: list[Row]) -> list:
    """«Asia» rows as the bank's statement lines (bank.record_lines), the opening balance aside."""
    lines, seen = [], Counter()
    for row in rows:
        if row.code == OPENING_CODE or not row.amount:
            continue
        line = bank.StatementLine(
            row=row.number,
            posted_at=datetime.datetime.combine(row.date, row.time or datetime.time()),
            reference=row.reference or "—",
            debit=row.money_out,
            credit=row.money_in,
            purpose=row.note,
        )
        seen[line.key] += 1
        line.occurrence = seen[line.key]
        lines.append(line)
    return lines


@transaction.atomic
def load(workbook: Workbook, desk: CashDesk, user=None) -> Result:
    """Load the sub-accounts and the earlier months of «Asia» onto the bank desk ``desk``."""
    missing = [account for account in SHEETS.values() if account not in desk.accounts]
    if missing:
        desk.accounts = [*desk.accounts, *missing]
        desk.save(update_fields=["accounts"])
    rates_changed = load_rates(workbook.rates)  # first: the rows are valued at these
    loader = Loader(desk, user)
    loader.result.rates = rates_changed
    rows = workbook.rows
    main_rows = rows.get(MAIN_SHEET, [])
    main_legs: set = set()
    block = rows.get("Азия блок", [])
    loader.reservations(block, main_legs)
    loader.conversions(block, {Account.BANK_USD: rows.get("Азия USD", []), Account.BANK_RUB: rows.get("RUBL", [])})
    loader.sales(rows.get("Азия экспорт", []), main_rows, main_legs)
    for name, account in SHEETS.items():
        loader.plain(rows.get(name, []), account)
    loader.main_account(workbook, main_rows, main_legs)
    loader.result.learned = learn_codes(workbook, desk)  # the bank's own lines filed as «Asia» codes them
    return loader.result


# --- The codes of «Asia» onto the bank's own lines ----------------------------------------------

LEARN_SHARE = Decimal("0.8")  # a counterparty learns a category that has at least this share of its money
LOCAL_SALES, LOCAL_SUPPLIERS = "Месный продажа", "Местные поставщики"


@dataclass
class Learned:
    matched: int = 0  # bank lines found for «Asia» rows
    changed: int = 0  # of them filed differently now
    counterparties: int = 0  # counterparties that learned a category
    unknown_codes: set = field(default_factory=set)
    missing_companies: set = field(default_factory=set)


class CodeBook:
    """What a «Фин оборот» code means for a bank line: a report line's category, or a company's money."""

    def __init__(self, desk: CashDesk):
        from finance_saber.reporting.models import ReportLine, Section

        self.desk = desk
        self.lines = {line.code: line for line in ReportLine.objects.filter(code__isnull=False)}
        self.tax_sections = {Section.TAX}
        self.companies = {
            company.report_code: company for company in Company.objects.filter(is_own=False, report_code__isnull=False)
        }
        self._categories: dict = {}

    def _category(self, article_name: str, name: str, kind: str, line=None) -> Category:
        key = (article_name, name)
        if key not in self._categories:
            article, _ = Article.objects.get_or_create(name=article_name, defaults={"kind": kind, "position": 900})
            category, _ = Category.objects.get_or_create(article=article, name=name, defaults={"report_line": line})
            if line is not None and category.report_line_id is None:
                category.report_line = line
                category.save(update_fields=["report_line"])
            self._categories[key] = category
        return self._categories[key]

    def resolve(self, code: Decimal, kind: str, current: Category, learned: Learned):
        """(category, company) for a line of ``kind`` with this code; None when the code says nothing."""
        if code >= FIRST_COMPANY_CODE and code not in NOT_COMPANIES:
            company = self.companies.get(code)
            if company is None:
                learned.missing_companies.add(code)
                return None
            if kind == Kind.INCOME:
                return self._category(LOCAL_SALES, LOCAL_SALES, ArticleKind.BOTH), company
            return self._category(LOCAL_SUPPLIERS, LOCAL_SUPPLIERS, ArticleKind.BOTH), company
        line = self.lines.get(int(code))
        if line is None:
            learned.unknown_codes.add(code)
            return None
        if current.report_line_id == line.pk and current.article.accepts(kind):
            return current, None
        for category in Category.objects.filter(report_line=line, is_active=True).select_related("article"):
            if category.article.accepts(kind) and category.article.is_available_on(self.desk):
                return category, None
        article = "Гос Бюджет" if line.section in self.tax_sections else FROM_WORKBOOK
        return self._category(article, line.name, ArticleKind.BOTH, line), None


def learn_codes(workbook: Workbook, desk: CashDesk) -> Learned:
    """File the main account's bank lines as «Asia» codes them, and let counterparties learn it.

    Each «Asia» row (not a transfer or a balance) is the bank line of the same day, amount and
    direction; the line takes the category the code means, and its company where the code is one.
    A counterparty whose lines mostly (80%) go to one category keeps it (Counterparty.category), so
    later statements file its lines the same way; the treasury, paid for many taxes, doesn't reach the
    share, and its payments are told apart by their purpose (purpose_rules).
    """
    from collections import defaultdict

    learned = Learned()
    book = CodeBook(desk)
    operations = defaultdict(list)
    for operation in (
        desk.operations.posted()
        .filter(account=Account.BANK, kind__in=[Kind.INCOME, Kind.EXPENSE])
        .select_related("category__article", "counterparty__company", "counterparty__article")
    ):
        operations[(operation.date, operation.amount, operation.kind)].append(operation)
    votes = defaultdict(lambda: defaultdict(Decimal))  # counterparty: {category: money}
    for row in workbook.rows.get(MAIN_SHEET, []):
        if row.code is None or row.code in TRANSFER_CODES or row.code == OPENING_CODE:
            continue
        candidates = operations.get((row.date, row.amount, row.kind))
        if not candidates:
            continue
        operation = candidates.pop(0)
        learned.matched += 1
        resolved = book.resolve(row.code, row.kind, operation.category, learned)
        if resolved is None:
            continue
        category, company = resolved
        changes = []
        if operation.category_id != category.pk:
            operation.category = category
            changes.append("category")
        counterparty = operation.counterparty
        if company is not None:
            if counterparty is not None and counterparty.company_id is None:
                counterparty.company = company
                counterparty.save(update_fields=["company"])
            elif (counterparty.company if counterparty else None) != company and operation.partner_id != company.pk:
                operation.partner = company
                changes.append("partner")
        if changes:
            operation.save(update_fields=[*changes, "updated_at"])
            learned.changed += 1
        if counterparty is not None:
            votes[counterparty][category] += row.amount
    for counterparty, by_category in votes.items():
        # The treasury takes many taxes and stays below the share: its payments go by their purpose.
        category, money = max(by_category.items(), key=lambda item: item[1])
        if money / sum(by_category.values()) >= LEARN_SHARE and counterparty.category_id != category.pk:
            counterparty.category = category
            counterparty.save(update_fields=["category"])
            learned.counterparties += 1
    return learned


# --- «Asia» against the bank's own lines ---------------------------------------------------------


SHIFT_DAYS = 5  # «Asia» and the bank's statement may date the same payment this many days apart


@dataclass
class MonthCheck:
    month: datetime.date
    asia_in: Decimal
    asia_out: Decimal
    bank_in: Decimal
    bank_out: Decimal

    @property
    def ok(self) -> bool:
        return abs(self.asia_in - self.bank_in) < 1 and abs(self.asia_out - self.bank_out) < 1


@dataclass
class Reconciliation:
    months: list = field(default_factory=list)  # [MonthCheck] of every month «Asia» has rows for
    missing: list = field(default_factory=list)  # [Row] of «Asia» with no bank line of its day, amount and direction
    extra: list = field(default_factory=list)  # [Operation] on the main account with no «Asia» row like it
    shifted: list = field(default_factory=list)  # [(Row, Operation)]: the same money, a few days apart

    @property
    def differing(self) -> list:
        return [month for month in self.months if not month.ok]


def _received(operation: Operation, side: str) -> Decimal:
    """What a line moved on the main account: a transfer into it, the amount it received."""
    if side == "in" and operation.kind == Kind.TRANSFER and operation.to_amount:
        return operation.to_amount
    return operation.amount


def reconcile(workbook: Workbook, desk: CashDesk) -> Reconciliation:
    """The main account month by month: what «Asia» has in and out against the bank desk's lines (income and
    transfers in, expenses and transfers out; the opening and balance corrections aside), and the rows of
    each side the other has no line of the same day, amount and direction for."""
    from collections import defaultdict

    rows = [row for row in workbook.rows.get(MAIN_SHEET, []) if row.code != OPENING_CODE and row.amount]
    result = Reconciliation()
    if not rows:
        return result
    months = sorted({row.date.replace(day=1) for row in rows})
    last = _month_end(months[-1])
    bookkeeping = Q(category__article__name__in=BOOKKEEPING_ARTICLES)
    operations = (
        desk.operations.posted()
        .filter(date__gte=months[0], date__lte=last)
        .filter(Q(account=Account.BANK) | Q(to_account=Account.BANK))
        .exclude(bookkeeping)
        .select_related("counterparty")
        .order_by("date", "pk")
    )
    lines = defaultdict(list)  # (day, amount, "in"/"out"): [operation]
    totals = defaultdict(lambda: [ZERO, ZERO])
    for operation in operations:
        month = operation.date.replace(day=1)
        if operation.account == Account.BANK and operation.kind == Kind.INCOME:
            side, amount = "in", operation.amount
        elif operation.to_account == Account.BANK and operation.kind == Kind.TRANSFER:
            side, amount = "in", operation.to_amount or operation.amount
        elif operation.account == Account.BANK:
            side, amount = "out", operation.amount
        else:
            continue
        totals[month][0 if side == "in" else 1] += amount
        lines[(operation.date, amount, side)].append(operation)
    asia = defaultdict(lambda: [ZERO, ZERO])
    for row in rows:
        side = "in" if row.money_in else "out"
        asia[row.date.replace(day=1)][0 if side == "in" else 1] += row.amount
        found = lines.get((row.date, row.amount, side))
        if found:
            found.pop(0)
        else:
            result.missing.append(row)
    extra = sorted((operation for found in lines.values() for operation in found),
                   key=lambda operation: (operation.date, operation.pk))  # fmt: skip
    sides = {}  # operation pk: "in"/"out"
    for (_day, _amount, side), found in lines.items():
        for operation in found:
            sides[operation.pk] = side
    missing = []
    for row in result.missing:  # the same amount and direction a few days apart: the books' date differs
        side = "in" if row.money_in else "out"
        twin = next((operation for operation in extra if sides[operation.pk] == side
                     and abs((operation.date - row.date).days) <= SHIFT_DAYS
                     and _received(operation, side) == row.amount), None)  # fmt: skip
        if twin is None:
            missing.append(row)
        else:
            extra.remove(twin)
            result.shifted.append((row, twin))
    result.missing, result.extra = missing, extra
    result.months = [MonthCheck(month, *asia[month], *totals[month]) for month in months]
    return result


@dataclass
class Added:
    created: int = 0
    duplicates: int = 0
    closed: int = 0  # rows of the closed period, left out


@transaction.atomic
def add_rows(desk: CashDesk, rows: list[Row], user=None) -> Added:
    """«Asia» rows the bank lacks, recorded as its statement lines and filed by their codes (learn_codes)."""
    from finance_saber.production import periods

    until = periods.closed_until()
    open_rows = [row for row in rows if until is None or row.date > until]
    report = bank.record_lines(desk, statement_lines(open_rows), user)
    learn_codes(Workbook(rows={MAIN_SHEET: open_rows}, opening=None), desk)
    return Added(report.created, report.duplicates, len(rows) - len(open_rows))


# «Asia» kept after a load, so the bank page compares it with the bank as the bank's lines change.
KEPT_DIR = Path(tempfile.gettempdir()) / "finance_saber_asia"
KEPT_DAYS = 7


def keep_rows(desk: CashDesk, rows: list[Row]):
    KEPT_DIR.mkdir(parents=True, exist_ok=True)
    data = [{"number": row.number, "date": row.date.isoformat(), "time": row.time.isoformat() if row.time else None,
             "code": str(row.code) if row.code is not None else None, "reference": row.reference, "note": row.note,
             "money_in": str(row.money_in) if row.money_in else None,
             "money_out": str(row.money_out) if row.money_out else None} for row in rows]  # fmt: skip
    (KEPT_DIR / f"{desk.slug}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def kept_rows(desk: CashDesk) -> list[Row] | None:
    """The last loaded «Asia» of the desk (a week at most); None: none kept."""
    path = KEPT_DIR / f"{desk.slug}.json"
    if not path.exists() or time.time() - path.stat().st_mtime > KEPT_DAYS * 86400:
        return None
    rows = []
    for item in json.loads(path.read_text(encoding="utf-8")):
        rows.append(Row(
            sheet=MAIN_SHEET, number=item["number"], date=datetime.date.fromisoformat(item["date"]),
            time=datetime.time.fromisoformat(item["time"]) if item["time"] else None,
            code=Decimal(item["code"]) if item["code"] is not None else None, reference=item["reference"],
            note=item["note"], money_in=Decimal(item["money_in"]) if item["money_in"] else None,
            money_out=Decimal(item["money_out"]) if item["money_out"] else None,
        ))  # fmt: skip
    return rows


def forget_rows(desk: CashDesk):
    (KEPT_DIR / f"{desk.slug}.json").unlink(missing_ok=True)
