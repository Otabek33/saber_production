"""The bank's statement of all our accounts (Asia Alliance Bank, «ABS/Клиент-Банк», CBreport…).

The bank exports it as an HTML table named .xls: one section per account («Cчет: 20208000700950671001
…»), each with its opening and closing balance and its lines — date and time, the other side as
"account/INN/name", document number, operation code, МФО, debit (out), credit (in), purpose.

The accounts are the bank desk's accounts, told by the account number's balance account and currency
(see ACCOUNTS): the main UZS account, the conversion block, the USD and RUB currency accounts and the
export (USD settlement) account. The salary project's account (23106…) is left out on purpose
(IGNORED): the payroll is paid when it leaves the main account, one line, not card by card.

Each line becomes, on the bank desk:

* a transfer, when the other side is another of our accounts (a reservation to the block…): one
  transfer, however many of the two sections the file has;
* a conversion, when UZS leave the block for the bank's positional account and the currency arrives on
  the USD or RUB account (paired by value, a few days apart at most), or export dollars are sold and
  the UZS arrive on the main account;
* otherwise an income or an expense: classified by the counterparty's article as any bank line
  (bank.py), or on the currency accounts as paying import suppliers / export proceeds.

Lines recorded before — from an earlier statement, or loaded from «Фин оборот» — are recognised (the
same account, day, amount and direction) and not added again; an old line that was really a transfer
(a reservation recorded as an expense) becomes the transfer. At the end each account's balance in the books
is compared with the statement's closing balance.
"""

import datetime
import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from html.parser import HTMLParser

from django.db import transaction

from . import bank
from .ledger import balances
from .models import (
    ACCOUNT_CURRENCY,
    BOOKKEEPING_ARTICLES,
    Account,
    Article,
    ArticleKind,
    CashDesk,
    Category,
    Counterparty,
    Kind,
    Operation,
)

CENT = Decimal("0.01")
# (balance account, currency code) of an account number -> the desk's account.
ACCOUNTS = {
    ("20208", "000"): Account.BANK,
    ("20208", "840"): Account.BANK_EXPORT,  # the USD settlement account: export proceeds arrive here
    ("22613", "000"): Account.BANK_BLOCK,
    ("22614", "840"): Account.BANK_USD,
    ("22614", "643"): Account.BANK_RUB,
}
# Accounts of ours the statement has but the books don't keep, and why (not reported as left out).
IGNORED = {
    ("23106", "000"): "salary project: the payroll is the payment from the main account, not each card",
}
POSITIONAL = "17101"  # the bank's positional accounts for conversions
CONVERSION_DAYS, SALE_DAYS, TOLERANCE = 5, 7, Decimal("0.03")
NOTE_RATE = re.compile(r"по курс\w*\s*([\d\s]+[.,]?\d*)", re.IGNORECASE)
TRANSFER_ARTICLE = "Конвертация"
TRANSFERS = {"reserve": "Резервирование на конвертацию", "conversion": "Конвертация валюты",
             "sale": "Продажа валюты", "move": "Переброска между счетами банка"}  # fmt: skip
IMPORT_SUPPLIERS = "Импорт поставщики"
EXPORT_INCOME = "Денежные поступления от экспорта"


class ReportError(Exception):
    """Not the bank's statement of accounts."""


@dataclass
class Line:
    account: str  # the desk's account this line is on
    number: str  # our account number
    row: int
    posted_at: datetime.datetime
    reference: str  # the other side: "account/INN/name"
    document: str
    operation: str
    debit: Decimal | None
    credit: Decimal | None
    purpose: str
    occurrence: int = 1
    done: bool = False

    @property
    def kind(self) -> str:
        return Kind.INCOME if self.credit else Kind.EXPENSE

    @property
    def amount(self) -> Decimal:
        return self.credit or self.debit

    @property
    def other_number(self) -> str:
        return Counterparty.parse_reference(self.reference)["account_number"]

    @property
    def date(self) -> datetime.date:
        return self.posted_at.date()

    @property
    def key(self) -> str:
        """As bank.StatementLine's key (the main account's lines match earlier uploads); others prefixed."""
        line = bank.StatementLine(row=self.row, posted_at=self.posted_at, reference=self.reference,
                                  debit=self.debit, credit=self.credit, document=self.document,
                                  occurrence=self.occurrence)  # fmt: skip
        return line.key if self.account == Account.BANK else f"bank:{self.account}:{line.key[5:]}"

    def rate(self) -> Decimal | None:
        match = NOTE_RATE.search(self.purpose)
        if not match:
            return None
        try:
            return Decimal(match.group(1).replace(" ", "").replace(",", ".").rstrip(".")) or None
        except InvalidOperation:
            return None


@dataclass
class Section:
    number: str
    account: str | None
    opening: Decimal
    closing: Decimal
    lines: list = field(default_factory=list)
    date_from: datetime.date | None = None  # the statement's period («c 01.10.2026 по 31.10.2026»)
    date_to: datetime.date | None = None


@dataclass
class Check:
    """An account: the statement's opening and closing against the books' for the same days."""

    account: str
    opening: Decimal
    books_opening: Decimal
    closing: Decimal
    books_closing: Decimal
    first: datetime.date | None = None  # the statement's first day: its opening is the balance before it

    @property
    def opening_difference(self) -> Decimal:
        return self.books_opening - self.opening

    @property
    def difference(self) -> Decimal:
        return self.books_closing - self.closing

    @property
    def period_difference(self) -> Decimal:
        """What the period itself is off by (a gap carried in from earlier months aside)."""
        return self.difference - self.opening_difference

    @property
    def ok(self) -> bool:
        return not self.difference


@dataclass
class Result:
    created: Counter = field(default_factory=Counter)  # {"income"/"expense"/"transfer"/"conversion"/...: n}
    adopted: int = 0  # already in the books (from «Фин оборот» or by hand): matched, not added
    converted: int = 0  # recorded before as an expense or income, really a transfer: turned into it
    duplicates: int = 0  # recorded from an earlier statement
    unclassified: int = 0
    skipped_accounts: list = field(default_factory=list)  # (number, lines): accounts the desk doesn't keep
    unpaired: list = field(default_factory=list)  # conversion legs without their other side
    checks: list = field(default_factory=list)  # [Check]
    # In the books for the statement's days and accounts, but not in the statement (a duplicate of an
    # earlier upload, a payment the bank didn't make…): listed to check, never removed here.
    extra: list = field(default_factory=list)
    dates: set = field(default_factory=set)

    @property
    def total(self) -> int:
        return sum(self.created.values())


class _Table(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


def is_report(content: bytes) -> bool:
    head = content[:2048].lstrip().lower()
    return head.startswith(b"<html") or b"<table" in head


def _money(text: str) -> Decimal | None:
    text = text.replace(" ", "").replace("\xa0", "").replace(",", ".")
    try:
        value = Decimal(text).quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    return value if value > 0 else None


def account_of(number: str) -> str | None:
    return ACCOUNTS.get((number[:5], number[5:8])) if len(number) >= 8 else None


def read(content: bytes) -> list[Section]:
    if not is_report(content):
        raise ReportError
    table = _Table()
    table.feed(content.decode("cp1251", errors="replace"))
    sections, section, seen, period = [], None, Counter(), (None, None)
    for index, row in enumerate(table.rows):
        text = " ".join(row)
        dates = re.search(r"c\s*(\d{2}\.\d{2}\.\d{4})\s*по\s*(\d{2}\.\d{2}\.\d{4})", text)
        if dates and len(row) <= 2:
            period = tuple(datetime.datetime.strptime(value, "%d.%m.%Y").date() for value in dates.groups())
            continue
        found = re.search(r"C?[Сс]?ч[её]т:\s*(\d{20})", text)
        if found and len(row) <= 2:
            section = Section(number=found.group(1), account=account_of(found.group(1)), opening=Decimal(0),
                              closing=Decimal(0), date_from=period[0], date_to=period[1])  # fmt: skip
            sections.append(section)
            continue
        if section is None:
            continue
        if "Остаток на начало" in text:
            numbers = re.findall(r"-?[\d ]+\.\d{2}", text)
            if len(numbers) >= 2:
                section.opening = Decimal(numbers[0].replace(" ", ""))
                section.closing = Decimal(numbers[1].replace(" ", ""))
            continue
        if len(row) != 8:
            continue
        try:
            posted_at = datetime.datetime.strptime(row[0], "%d.%m.%Y %H:%M:%S")
        except ValueError:
            continue
        debit, credit = _money(row[5]), _money(row[6])
        if not debit and not credit:
            continue
        line = Line(account=section.account or "", number=section.number, row=index + 1, posted_at=posted_at,
                    reference=row[1], document=row[2][:50], operation=row[3], debit=debit, credit=credit,
                    purpose=row[7])  # fmt: skip
        identity = (section.number, posted_at, line.document, line.reference, line.kind, line.amount)
        seen[identity] += 1
        line.occurrence = seen[identity]
        section.lines.append(line)
    if not sections:
        raise ReportError
    return sections


class Recorder:
    def __init__(self, desk: CashDesk, user=None):
        self.desk, self.user = desk, user
        self.result = Result()
        self.sources = set(desk.operations.exclude(source="").values_list("source", flat=True))
        self.claimed: set[int] = set()
        self.counterparties = {c.reference: c for c in Counterparty.objects.select_related("article", "company")}
        self._categories = {}

    # --- helpers -------------------------------------------------------------------------------

    def category(self, article_name: str, name: str, kind: str) -> Category:
        key = (article_name, name)
        if key not in self._categories:
            article, _ = Article.objects.get_or_create(name=article_name, defaults={"kind": kind, "position": 900})
            self._categories[key] = Category.objects.get_or_create(article=article, name=name)[0]
        return self._categories[key]

    def counterparty(self, line: Line) -> Counterparty | None:
        if not line.reference:
            return None
        found = self.counterparties.get(line.reference)
        if found is None:
            found = Counterparty.objects.create(reference=line.reference[:255],
                                                **Counterparty.parse_reference(line.reference))  # fmt: skip
            self.counterparties[line.reference] = found
        return found

    def recorded(self, line: Line) -> bool:
        """From an earlier statement: that operation is this line (and no other line may take it)."""
        if line.key not in self.sources:
            return False
        earlier = self.desk.operations.filter(source=line.key).values_list("pk", flat=True).first()
        if earlier is not None:
            self.claimed.add(earlier)
        self.result.duplicates += 1
        return True

    def find(self, **lookup) -> Operation | None:
        found = self.desk.operations.posted().filter(**lookup).exclude(pk__in=self.claimed).first()
        if found is not None:
            self.claimed.add(found.pk)
        return found

    def adopt(self, operation: Operation, line: Line):
        """An operation already in the books is this line: it takes the line's key (and its details)."""
        if not operation.source.startswith("bank:"):
            operation.source = line.key
            operation.document_number = operation.document_number or line.document
            operation.counterparty = operation.counterparty or self.counterparty(line)
            operation.save(update_fields=["source", "document_number", "counterparty", "updated_at"])
        self.sources.add(line.key)
        self.result.adopted += 1

    def save(self, operation: Operation, line: Line, kind_counted: str):
        operation.full_clean(validate_unique=False)
        operation.save()
        self.sources.add(line.key)
        self.claimed.add(operation.pk)
        self.result.created[kind_counted] += 1
        self.result.dates.add(operation.date)

    # --- transfers between our accounts and conversions ---------------------------------------

    def transfer(self, line: Line, account, to_account, amount, to_amount, name, rate=None, partner_line=None):
        """One transfer for a line (and its other side, if the file has it)."""
        keys = {line.key} | ({partner_line.key} if partner_line is not None else set())
        if keys & self.sources:  # from an earlier statement: already the transfer, or recorded as an expense
            earlier = self.desk.operations.filter(source__in=keys).first()  # claimed for this line already
            self.sources |= keys
            if earlier is None or earlier.kind == Kind.TRANSFER:
                if earlier is not None:
                    self.claimed.add(earlier.pk)
                self.result.duplicates += 1
                return
            self.claimed.add(earlier.pk)
            self.make_transfer(earlier, account, to_account, amount, to_amount, name, rate)
            return
        existing = self.find(kind=Kind.TRANSFER, account=account, to_account=to_account, amount=amount,
                             date__gte=line.date - datetime.timedelta(days=SALE_DAYS),
                             date__lte=line.date + datetime.timedelta(days=SALE_DAYS))  # fmt: skip
        if existing is not None:
            self.adopt(existing, line)
            return
        # Recorded before as money leaving (or arriving) on its own: it was this transfer.
        old = self.find(kind=Kind.EXPENSE, account=account, amount=amount, date=line.date) or self.find(
            kind=Kind.INCOME, account=to_account, amount=to_amount, date=line.date
        )
        category = self.category(TRANSFER_ARTICLE, TRANSFERS[name], ArticleKind.TRANSFER)
        if old is not None:
            if not old.source.startswith("bank:"):
                old.source = line.key
            self.make_transfer(old, account, to_account, amount, to_amount, name, rate)
            self.sources.add(line.key)
            return
        self.save(Operation(desk=self.desk, kind=Kind.TRANSFER, date=line.date, category=category, account=account,
                            amount=amount, to_account=to_account, to_amount=to_amount, rate=rate,
                            note=line.purpose[:500], counterparty=self.counterparty(line),
                            document_number=line.document, source=line.key, created_by=self.user),
                  line, "transfer" if name in ("move", "reserve") else "conversion")  # fmt: skip
        if partner_line is not None:
            self.sources.add(partner_line.key)

    def make_transfer(self, operation: Operation, account, to_account, amount, to_amount, name, rate=None):
        """An operation recorded as money leaving or arriving on its own: really this transfer."""
        operation.kind, operation.account, operation.to_account = Kind.TRANSFER, account, to_account
        operation.amount, operation.to_amount, operation.rate = amount, to_amount, rate
        operation.category = self.category(TRANSFER_ARTICLE, TRANSFERS[name], ArticleKind.TRANSFER)
        operation.partner = None
        operation.full_clean(validate_unique=False)
        operation.save()
        self.result.converted += 1

    def own_transfers(self, lines: list[Line], own: dict):
        """Between our accounts: by the debit line where the file has it, else by the credit line."""
        debits = {}
        for line in lines:
            other = own.get(line.other_number)
            if other and other != line.account and line.debit:
                debits[(line.account, other, line.date, line.debit)] = line
        for line in lines:
            other = own.get(line.other_number)
            if not other or other == line.account or line.done:
                continue
            line.done = True
            if line.debit:
                pair = next((each for each in lines if not each.done and each.account == other and each.credit
                             and each.credit == line.debit and each.date == line.date
                             and own.get(each.other_number) == line.account), None)  # fmt: skip
                if pair is not None:
                    pair.done = True
                name = "reserve" if other == Account.BANK_BLOCK else "move"
                self.transfer(line, line.account, other, line.debit, line.debit, name, partner_line=pair)
            elif (other, line.account, line.date, line.credit) not in debits:
                name = "reserve" if line.account == Account.BANK_BLOCK else "move"
                self.transfer(line, other, line.account, line.credit, line.credit, name)

    def conversions(self, lines: list[Line]):
        """UZS out of the block to the positional account ↔ currency into the USD or RUB account."""
        outs = [line for line in lines if not line.done and line.account == Account.BANK_BLOCK and line.debit
                and line.other_number.startswith(POSITIONAL)]  # fmt: skip
        ins = [line for line in lines if not line.done and line.account in (Account.BANK_USD, Account.BANK_RUB)
               and line.credit and line.other_number.startswith(POSITIONAL)]  # fmt: skip
        for out in outs:
            best, score = None, None
            for arrival in ins:
                if arrival.done or abs((arrival.date - out.date).days) > CONVERSION_DAYS:
                    continue
                rate = arrival.rate()
                if not rate:
                    continue
                gap = abs(arrival.credit * rate - out.debit) / out.debit
                key = (abs((arrival.date - out.date).days), gap)
                if gap <= TOLERANCE and (score is None or key < score):
                    best, score = arrival, key
            if best is None:
                continue
            out.done = best.done = True
            rate = (out.debit / best.credit).quantize(CENT, rounding=ROUND_HALF_UP)
            self.transfer(out, Account.BANK_BLOCK, best.account, out.debit, best.credit, "conversion", rate, best)

    def sales(self, lines: list[Line]):
        """Export (or USD) dollars sold to the positional account ↔ the UZS arriving on the main account."""
        outs = [line for line in lines if not line.done and line.account in (Account.BANK_EXPORT, Account.BANK_USD)
                and line.debit and line.other_number.startswith(POSITIONAL)]  # fmt: skip
        ins = [line for line in lines if not line.done and line.account == Account.BANK and line.credit
               and line.other_number.startswith(POSITIONAL)]  # fmt: skip
        for out in outs:
            expected = out.rate()
            best, score = None, None
            for arrival in ins:
                days = (arrival.date - out.date).days
                if arrival.done or not 0 <= days <= SALE_DAYS:
                    continue
                rate = expected or arrival.rate()
                gap = abs(arrival.credit / out.debit - rate) / rate if rate else Decimal(1)
                if gap <= Decimal("0.1") and (score is None or (days, gap) < score):
                    best, score = arrival, (days, gap)
            if best is None:
                continue
            out.done = best.done = True
            rate = (best.credit / out.debit).quantize(CENT, rounding=ROUND_HALF_UP)
            self.transfer(out, out.account, Account.BANK, out.debit, best.credit, "sale", rate, best)

    # --- everything else -----------------------------------------------------------------------

    def plain(self, line: Line):
        if self.recorded(line):
            return
        existing = self.find(kind=line.kind, account=line.account, amount=line.amount, date=line.date)
        if existing is not None:
            self.adopt(existing, line)
            return
        counterparty = self.counterparty(line)
        if line.other_number.startswith(POSITIONAL):  # a conversion leg whose other side isn't in the file
            self.result.unpaired.append(line)
            category, classified = bank.unsorted_category(line.kind), False
        else:
            category, classified = bank.bank_category(self.desk, counterparty, line.kind, line.purpose)
            if not classified:
                category, classified = self.default_category(line)
        self.result.unclassified += not classified
        operation = Operation(desk=self.desk, kind=line.kind, date=line.date, category=category, account=line.account,
                              amount=line.amount, counterparty=counterparty, document_number=line.document,
                              note=line.purpose[:500], source=line.key, created_by=self.user)  # fmt: skip
        self.save(operation, line, line.kind)

    def default_category(self, line: Line) -> tuple[Category, bool]:
        """A line whose counterparty has no article: by the account it is on."""
        if line.account in (Account.BANK_USD, Account.BANK_RUB, Account.BANK_EXPORT):
            if line.kind == Kind.EXPENSE:
                return self.category(IMPORT_SUPPLIERS, IMPORT_SUPPLIERS, ArticleKind.EXPENSE), True
            return self.category(EXPORT_INCOME, EXPORT_INCOME, ArticleKind.INCOME), True
        return bank.unsorted_category(line.kind), False


@transaction.atomic
def record(sections: list[Section], desk: CashDesk, user=None) -> Result:
    """Record the statement's lines on the bank desk ``desk`` (see the module's description)."""
    recorder = Recorder(desk, user)
    result = recorder.result
    missing = [s.account for s in sections if s.account and s.lines and s.account not in desk.accounts]
    if missing:
        desk.accounts = [*desk.accounts, *dict.fromkeys(missing)]
        desk.save(update_fields=["accounts"])
    kept = [section for section in sections if section.account]
    for section in sections:
        if not section.account and section.lines and (section.number[:5], section.number[5:8]) not in IGNORED:
            result.skipped_accounts.append((section.number, len(section.lines)))
    own = {section.number: section.account for section in kept}
    lines = [line for section in kept for line in section.lines]
    # Lines recorded from an earlier statement are this statement's lines first: claimed before any matching.
    for line in lines:
        if line.key in recorder.sources:
            earlier = desk.operations.filter(source=line.key).values_list("pk", flat=True).first()
            if earlier is not None:
                recorder.claimed.add(earlier)
    recorder.own_transfers(lines, own)
    recorder.conversions(lines)
    recorder.sales(lines)
    for line in lines:
        if not line.done:
            recorder.plain(line)
    if lines:
        first = min(section.date_from or min(line.date for line in lines) for section in kept)
        last = max(section.date_to or max(line.date for line in lines) for section in kept)
        accounts = [section.account for section in kept]
        from django.db.models import Q

        result.extra = list(
            desk.operations.posted()
            .filter(date__gte=first, date__lte=last)
            .filter(Q(account__in=accounts) | Q(to_account__in=accounts))
            .exclude(pk__in=recorder.claimed)
            .select_related("counterparty", "category")
            .order_by("date", "pk")
        )
    # Each account in the books against the statement: opening and closing of its period.
    for section in kept:
        if not (section.lines or section.opening or section.closing):
            continue
        last = section.date_to or max((line.date for line in section.lines), default=None)
        first = section.date_from or min((line.date for line in section.lines), default=last)
        opening = balances(desk.operations.filter(date__lt=first))[section.account]
        closing = balances(desk.operations.filter(date__lte=last))[section.account]
        result.checks.append(Check(section.account, section.opening, opening, section.closing, closing, first))
    return result


CORRECTION = {Kind.INCOME: ("Корректировка остатка (+)", "Сверка с выпиской банка"),
              Kind.EXPENSE: ("Корректировка остатка (−)", "Сверка с выпиской банка")}  # fmt: skip


@dataclass
class Correction:
    operation: Operation | None  # None: the books agree with the bank already
    asked: datetime.date  # the day the bank's opening is at the end of
    moved: bool = False  # that day is in the closed period: dated on the first open day instead


def correct_opening(desk: CashDesk, account: str, first: datetime.date, bank_opening: Decimal,
                    user=None) -> Correction:  # fmt: skip
    """Make the books' balance of ``account`` before ``first`` the bank's statement's opening: one «Корректировка
    остатка» entry (bookkeeping, not money in or out) for the difference, dated the day before — or, that day being
    in the closed period, the first open day (the books then agree from that day's end)."""
    from finance_saber.production import periods

    asked = first - datetime.timedelta(days=1)
    books = balances(desk.operations.filter(date__lt=first))[account]
    difference = (bank_opening - books).quantize(Decimal("0.01"))
    if not difference:
        return Correction(None, asked)
    until = periods.closed_until()
    day = until + datetime.timedelta(days=1) if until is not None and asked <= until else asked
    kind = Kind.INCOME if difference > 0 else Kind.EXPENSE
    article_name, category_name = CORRECTION[kind]
    article = Article.objects.filter(name=article_name).first() or Article.objects.create(
        name=article_name, kind=kind, position=999, in_cash_flow=article_name not in BOOKKEEPING_ARTICLES
    )
    category = (Category.objects.filter(article=article, name=category_name).first()
                or Category.objects.create(article=article, name=category_name))  # fmt: skip
    currency = ACCOUNT_CURRENCY[account]
    source = base = f"correction:{account}:{day.isoformat()}"
    number = 1
    while desk.operations.filter(source=source).exists():
        number += 1
        source = f"{base}:{number}"
    note = (f"Корректировка остатка по выписке банка на {first:%d.%m.%Y}: в учёте {_money_text(books)}, "
            f"у банка {_money_text(bank_opening)} {currency}")  # fmt: skip
    if day != asked:
        note += f" (на {asked:%d.%m.%Y} период закрыт)"
    operation = Operation.objects.create(
        desk=desk, kind=kind, date=day, category=category, account=account, amount=abs(difference),
        note=note[:500], source=source, created_by=user,
    )  # fmt: skip
    return Correction(operation, asked, moved=day != asked)


def _money_text(value: Decimal) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",").replace("-", "−")
