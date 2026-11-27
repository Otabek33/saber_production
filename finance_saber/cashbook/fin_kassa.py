"""A month of the cash desk from «Фин оборот»: its sheets «Касса» (cash) and «П-касса» (the card).

«Касса»: the date, the purpose and who spent it, the «Код», money in and out in UZS («Сум-приход»,
«сум-расход», each with its rate) and in actual dollars («Приход-USD», «Расход-USD»; «USD-приход» and
«USD-расход» are only the UZS in dollars). «П-касса»: the card's money in and out in UZS.

The month's operations on the cash desk are replaced: the sheets' rows are recorded, what was there
and a row repeats (the same day, type, accounts and amount) is removed as a duplicate, and anything
else that was there is cancelled (kept, struck through, restorable) to be looked at —

* a row of «Касса» with UZS one way and dollars the other: an exchange inside the cash (one transfer);
* money between «Касса» and «П-касса» (cash put on the card, an exchange paid by card): one transfer,
  the two rows paired by day and amount (or by the rate, when one side is dollars);
* every other row: an income or expense on cash UZS, cash USD or the card, filed by its «Код» as the
  bank's lines are (fin_turnover.CodeBook: a report line's category, or the company's money).

Rows coded 149 (an exchange difference worked out in the sheet) and 150 (the opening balance) aren't
movements and are left out. Loading the same month again replaces it again.
"""

import datetime
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction

from . import bank
from .fin_turnover import FROM_WORKBOOK, CodeBook, Learned, WorkbookError, _money
from .models import Account, Article, ArticleKind, CashDesk, Category, Kind, Operation

CENT = Decimal("0.01")
CASH_SHEET, CARD_SHEET = "Касса", "П-касса"
SKIP_CODES = {Decimal(149), Decimal(150)}
TRANSFER_CODES = {Decimal(70), Decimal(71), Decimal(72)}
TRANSFER_ARTICLE = "Переброска на карту"  # the desk's own transfer article
EXCHANGE_ARTICLE = "Обмена валюты"
RATE_RANGE = (Decimal(9000), Decimal(16000))  # UZS per USD a cash exchange can be at


@dataclass
class Row:
    sheet: str
    number: int
    date: datetime.date
    note: str
    code: Decimal | None
    uzs_in: Decimal | None = None
    uzs_out: Decimal | None = None
    usd_in: Decimal | None = None  # actual dollars
    usd_out: Decimal | None = None
    rate: Decimal | None = None
    used: bool = False

    @property
    def moves(self) -> list:
        """(account, kind, amount) of the row: one, or two for an exchange."""
        result = []
        account = Account.CARD if self.sheet == CARD_SHEET else Account.CASH_UZS
        if self.uzs_in:
            result.append((account, Kind.INCOME, self.uzs_in))
        if self.uzs_out:
            result.append((account, Kind.EXPENSE, self.uzs_out))
        if self.usd_in:
            result.append((Account.CASH_USD, Kind.INCOME, self.usd_in))
        if self.usd_out:
            result.append((Account.CASH_USD, Kind.EXPENSE, self.usd_out))
        return result


@dataclass
class Result:
    cancelled: int = 0  # operations there before, without a twin among the sheets' rows: kept, struck through
    duplicates: int = 0  # operations there before that a sheet's row repeats (same day, type, account, amount): removed
    created: Counter = field(default_factory=Counter)
    unpaired: list = field(default_factory=list)  # transfer rows without their other side: recorded as income/expense
    skipped: int = 0
    learned: Learned = field(default_factory=Learned)
    checks: list = field(default_factory=list)  # (account, workbook balance at the month's end, books)

    @property
    def total(self) -> int:
        return sum(self.created.values())


def _code(value) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    return Decimal(str(value)).quantize(Decimal("0.1"))


def _rate(value) -> Decimal | None:
    rate = _money(value)
    return rate if rate and RATE_RANGE[0] <= rate <= RATE_RANGE[1] else None


def read(file, month: datetime.date) -> tuple[list[Row], dict]:
    """The month's rows of both sheets, and their balances at the month's end ({account: amount})."""
    import openpyxl

    try:
        book = openpyxl.load_workbook(file, data_only=True, read_only=True)
    except Exception as error:  # a broken or non-Excel file
        raise WorkbookError from error
    if CASH_SHEET not in book.sheetnames or CARD_SHEET not in book.sheetnames:
        raise WorkbookError
    first = month.replace(day=1)
    last = (first + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)
    rows, balances = [], {}
    # «Касса»: B date, C purpose, E who, F code, G UZS in, H rate, J USD in, L UZS out, M rate, O USD out,
    # Q UZS balance, S USD balance
    for number, cells in enumerate(book[CASH_SHEET].iter_rows(min_row=3, max_col=22, values_only=True), start=3):
        date = cells[1]
        if not isinstance(date, datetime.datetime) or not first <= date.date() <= last:
            continue
        note = " · ".join(str(value).strip() for value in (cells[2], cells[4]) if value)
        row = Row(CASH_SHEET, number, date.date(), note[:500], _code(cells[5]), _money(cells[6]), _money(cells[11]),
                  _money(cells[9]), _money(cells[14]), _rate(cells[7]) or _rate(cells[12]))  # fmt: skip
        if isinstance(cells[16], int | float):
            balances[Account.CASH_UZS] = Decimal(str(cells[16])).quantize(CENT, rounding=ROUND_HALF_UP)
        if isinstance(cells[18], int | float):
            balances[Account.CASH_USD] = Decimal(str(cells[18])).quantize(CENT, rounding=ROUND_HALF_UP)
        if row.moves:
            rows.append(row)
    # «П-касса»: B date, C purpose, D who, F code, G in, H out, K rate, M balance
    for number, cells in enumerate(book[CARD_SHEET].iter_rows(min_row=3, max_col=16, values_only=True), start=3):
        date = cells[1]
        if not isinstance(date, datetime.datetime) or not first <= date.date() <= last:
            continue
        note = " · ".join(str(value).strip() for value in (cells[2], cells[3]) if value)
        row = Row(CARD_SHEET, number, date.date(), note[:500], _code(cells[5]), _money(cells[6]), _money(cells[7]),
                  rate=_rate(cells[10]))  # fmt: skip
        if isinstance(cells[12], int | float):
            balances[Account.CARD] = Decimal(str(cells[12])).quantize(CENT, rounding=ROUND_HALF_UP)
        if row.moves:
            rows.append(row)
    return rows, balances


class Recorder:
    def __init__(self, desk: CashDesk, user=None):
        self.desk, self.user = desk, user
        self.result = Result()
        self.book = CodeBook(desk)
        self.seen = Counter()
        self._categories = {}

    def category(self, article_name: str, kind: str) -> Category:
        if article_name not in self._categories:
            article, _ = Article.objects.get_or_create(name=article_name, defaults={"kind": kind})
            self._categories[article_name] = Category.objects.get_or_create(article=article, name=article_name)[0]
        return self._categories[article_name]

    def source(self, *parts) -> str:
        key = "fin-kassa:" + ":".join(str(part) for part in parts)
        self.seen[key] += 1
        return key if self.seen[key] == 1 else f"{key}#{self.seen[key]}"

    def save(self, operation: Operation, what: str):
        operation.full_clean(validate_unique=False)
        operation.save()
        self.result.created[what] += 1

    def transfer_category(self, row: Row, exchange: bool) -> Category:
        """The transfer's category by the row's code (70 конвертация, 71 обмен, 72 переброска), as the sheet."""
        from finance_saber.reporting.models import ReportLine

        article_name = EXCHANGE_ARTICLE if exchange else TRANSFER_ARTICLE
        code = int(row.code) if row.code in TRANSFER_CODES else (71 if exchange else 72)
        line = ReportLine.objects.filter(code=code).first()
        key = (article_name, code)
        if key not in self._categories:
            article, _ = Article.objects.get_or_create(name=article_name, defaults={"kind": ArticleKind.TRANSFER})
            usual = 71 if exchange else 72  # the article's own code: its own-named category
            name = article_name if line is None or line.code == usual else f"{article_name} ({line.name})"
            category, _ = Category.objects.get_or_create(article=article, name=name, defaults={"report_line": line})
            if line is not None and category.report_line_id != line.pk and name != article_name:
                category.report_line = line
                category.save(update_fields=["report_line"])
            self._categories[key] = category
        return self._categories[key]

    def transfer(self, row: Row, account, to_account, amount, to_amount, exchange: bool, rate=None):
        # The sheet's own rate column («Курс»), as it values the UZS side; else the exchange's effective rate.
        rate = row.rate or rate
        self.save(Operation(desk=self.desk, kind=Kind.TRANSFER, date=row.date,
                            category=self.transfer_category(row, exchange), account=account, amount=amount,
                            to_account=to_account, to_amount=to_amount, rate=rate, note=row.note,
                            source=self.source(row.date, account, to_account, amount), created_by=self.user),
                  "exchange" if exchange else "transfer")  # fmt: skip

    def classify(self, row: Row, kind: str):
        """(category, partner) for a row by its code, as the bank's lines (else «Не распределено»)."""
        unsorted = bank.unsorted_category(kind)
        if row.code is None:
            return unsorted, None
        resolved = self.book.resolve(row.code, kind, unsorted, self.result.learned)
        if resolved is None:
            return unsorted, None
        category, company = resolved
        if not (category.article.accepts(kind) and category.article.is_available_on(self.desk)):
            # The article is the bank's only: the same report line under «Фин оборот», usable everywhere.
            line = category.report_line
            article, _ = Article.objects.get_or_create(name=FROM_WORKBOOK, defaults={"kind": ArticleKind.BOTH})
            name = line.name if line is not None else category.name
            category, _ = Category.objects.get_or_create(article=article, name=name, defaults={"report_line": line})
        return category, company

    def plain(self, row: Row):
        for account, kind, amount in row.moves:
            category, company = self.classify(row, kind)
            rate = row.rate if account != Account.CARD else None
            operation = Operation(desk=self.desk, kind=kind, date=row.date, category=category, account=account,
                                  amount=amount, rate=rate, partner=company, note=row.note,
                                  source=self.source(row.date, account, kind, amount),
                                  created_by=self.user)  # fmt: skip
            self.save(operation, kind)


def _pairs(cash: list[Row], card: list[Row]):
    """Transfer rows of «Касса» and «П-касса» that are the two sides of one move: (cash row, card row)."""
    for row in cash:
        if row.used:
            continue
        for other in card:
            if other.used or other.date != row.date:
                continue
            # cash in ← card out, or cash out → card in; in UZS the same amount, in dollars at a sane rate
            if row.uzs_in and other.uzs_out == row.uzs_in or row.uzs_out and other.uzs_in == row.uzs_out:
                yield row, other
                break
            dollars = row.usd_in or row.usd_out
            uzs = other.uzs_out if row.usd_in else other.uzs_in
            if dollars and uzs and RATE_RANGE[0] <= uzs / dollars <= RATE_RANGE[1]:
                yield row, other
                break


@transaction.atomic
def load(rows: list[Row], balances: dict, month: datetime.date, desk: CashDesk, user=None) -> Result:
    """Replace the month of ``desk`` (the cash desk with cash and card) with the sheets' rows."""
    from .ledger import balances as books

    recorder = Recorder(desk, user)
    result = recorder.result
    first = month.replace(day=1)
    last = (first + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)
    month_operations = desk.operations.filter(date__gte=first, date__lte=last)
    month_operations.filter(source__startswith="fin-kassa:").delete()  # this import's own earlier load: replaced
    old = month_operations.filter(is_cancelled=False)
    result.cancelled = old.count()
    for operation in old:
        operation.is_cancelled = True
        operation.note = f"{operation.note} — заменено данными «Фин оборот»"[:500]
        operation.save(update_fields=["is_cancelled", "note", "updated_at"])
    kept = []
    for row in rows:
        if row.code in SKIP_CODES:  # the sheet's own exchange difference and opening balance: no movement
            result.skipped += 1
        else:
            kept.append(row)
    rows = kept
    by_sheet = defaultdict(list)
    for row in rows:
        by_sheet[row.sheet].append(row)
    # An exchange on one row of «Касса»: UZS one way, dollars the other.
    for row in by_sheet[CASH_SHEET]:
        if row.uzs_in and row.usd_out:
            row.used = True
            recorder.transfer(row, Account.CASH_USD, Account.CASH_UZS, row.usd_out, row.uzs_in, True,
                              (row.uzs_in / row.usd_out).quantize(CENT))  # fmt: skip
        elif row.uzs_out and row.usd_in:
            row.used = True
            recorder.transfer(row, Account.CASH_UZS, Account.CASH_USD, row.uzs_out, row.usd_in, True,
                              (row.uzs_out / row.usd_in).quantize(CENT))  # fmt: skip
    cash = [row for row in by_sheet[CASH_SHEET] if not row.used and row.code in TRANSFER_CODES]
    card = [row for row in by_sheet[CARD_SHEET] if row.code in TRANSFER_CODES]
    for row, other in list(_pairs(cash, card)):
        row.used = other.used = True
        if row.uzs_in:  # card → cash
            recorder.transfer(row, Account.CARD, Account.CASH_UZS, other.uzs_out, row.uzs_in, False)
        elif row.uzs_out:  # cash → card
            recorder.transfer(row, Account.CASH_UZS, Account.CARD, row.uzs_out, other.uzs_in, False)
        elif row.usd_in:  # dollars bought with the card
            recorder.transfer(row, Account.CARD, Account.CASH_USD, other.uzs_out, row.usd_in, True,
                              (other.uzs_out / row.usd_in).quantize(CENT))  # fmt: skip
        else:  # dollars sold onto the card
            recorder.transfer(row, Account.CASH_USD, Account.CARD, row.usd_out, other.uzs_in, True,
                              (other.uzs_in / row.usd_out).quantize(CENT))  # fmt: skip
    for row in rows:
        if row.used:
            continue
        if row.code in TRANSFER_CODES:
            result.unpaired.append(row)
        recorder.plain(row)
    # What was there and the sheets repeat (same day, type, accounts, amount) is a duplicate: removed, one
    # for one; the rest stays cancelled, to be looked at.
    twins = defaultdict(int)
    for key in month_operations.filter(source__startswith="fin-kassa:").values_list(
        "date", "kind", "account", "to_account", "amount"
    ):
        twins[key] += 1
    repeated = []
    for operation in month_operations.filter(is_cancelled=True).exclude(source__startswith="fin-kassa:").order_by("pk"):
        key = (operation.date, operation.kind, operation.account, operation.to_account, operation.amount)
        if twins[key]:
            twins[key] -= 1
            repeated.append(operation.pk)
    desk.operations.filter(pk__in=repeated).delete()
    result.duplicates = len(repeated)
    result.cancelled = month_operations.filter(is_cancelled=True).count()
    totals = books(desk.operations.filter(date__lte=last))
    for account, amount in balances.items():
        result.checks.append((account, amount, totals[account]))
    return result
