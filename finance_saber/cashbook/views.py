import datetime
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.messages.views import SuccessMessageMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, F, Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import formats, timezone
from django.utils.dateparse import parse_date
from django.utils.functional import cached_property
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DetailView, ListView, TemplateView, UpdateView

from finance_saber.core.permissions import PermissionMixin, permission

from . import bank, bank_report, company_files, exports, handbooks, importer, workbook
from .forms import (
    ArticleForm,
    CategoryForm,
    CompanyBankAccountFormSet,
    CompanyForm,
    CounterpartyForm,
    HandbookUploadForm,
    LedgerFilterForm,
    OperationForm,
    RegionForm,
    StatementUploadForm,
    WorkbookImportForm,
    WorkbookUploadForm,
)
from .ledger import build_ledger
from .models import (
    ACCOUNT_CURRENCY,
    ACCOUNT_DISPLAY,
    Account,
    Article,
    ArticleKind,
    CashDesk,
    Category,
    Company,
    Counterparty,
    Kind,
    Operation,
    Region,
)


def safe_next(request, url, fallback):
    """``url`` if it points back into this site, else ``fallback`` (avoids open redirects)."""
    allowed_hosts = {request.get_host()}
    if url and url_has_allowed_host_and_scheme(url, allowed_hosts=allowed_hosts, require_https=request.is_secure()):
        return url
    return fallback


@permission(view="cashbook.view_operation")
def index(request):
    """The menu's "Cash desk" link: open the first active desk."""
    desk = CashDesk.objects.filter(is_active=True).first()
    if desk is None:
        messages.info(request, _("There is no cash desk yet. Add one in the admin."))
        return redirect("core:home")
    return redirect(desk)


class DeskMixin:
    @cached_property
    def desk(self):
        return get_object_or_404(CashDesk, slug=self.kwargs["desk"], is_active=True)

    def get_context_data(self, **kwargs):
        accounts = [
            {"value": value, "label": label, "currency": ACCOUNT_CURRENCY[value], **ACCOUNT_DISPLAY[value]}
            for value, label in self.desk.account_choices
        ]
        return super().get_context_data(
            desk=self.desk,
            desks=CashDesk.objects.filter(is_active=True),
            accounts=accounts,
            kinds=Kind,
            **kwargs,
        )


COMPACT_FROM = 3  # accounts shown as columns at most; more: one column with the account beside each amount


class OperationListView(PermissionMixin, DeskMixin, TemplateView):
    """The cash desk sheet: entry form on top, operations with running balances below.

    GET shows the ledger for the filtered period (this month by default). POST
    adds an operation and redirects back, keeping the filters and the entered
    date and type, so several operations can be entered in a row.
    """

    template_name = "cashbook/operation_list.html"
    view_permission = "cashbook.view_operation"
    permission_required = "cashbook.add_operation"
    PAGE_SIZE = 20

    def default_filters(self):
        today = timezone.localdate()
        return {"date_from": today.replace(day=1), "date_to": today}

    def get_filters(self):
        defaults = self.default_filters()
        form = LedgerFilterForm({**defaults, **self.request.GET.dict()}, desk=self.desk)
        if not form.is_valid():
            return form, defaults
        return form, form.cleaned_data

    def count_active_filters(self, filters) -> int:
        """Filters changed from the defaults (this month, everything shown), for the toolbar badge."""
        defaults = self.default_filters()
        changed_dates = any(filters.get(name) != value for name, value in defaults.items())
        return changed_dates + sum(bool(filters.get(name)) for name in ("kind", "article", "account", "region", "q"))

    def get_entry_form(self, data=None):
        last = self.desk.operations.order_by("-id").first()
        initial = {
            "kind": self.request.GET.get("entry_kind") or Kind.EXPENSE,
            "date": self.request.GET.get("entry_date") or timezone.localdate(),
            "account": self.desk.accounts[0],
            "rate": last.rate if last else None,
        }
        return OperationForm(data, initial=initial, desk=self.desk)

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") == "xlsx":
            if not request.user.has_perm("cashbook.export_operations"):
                raise PermissionDenied
            return self.export()
        return self.render_to_response(self.get_context_data(entry_form=self.get_entry_form()))

    def post(self, request, *args, **kwargs):
        form = self.get_entry_form(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(entry_form=form), status=400)
        operation = form.save(commit=False)
        operation.created_by = request.user
        operation.save()
        messages.success(request, _("Operation added."))
        # Keep the filters, prefill the next entry, and open the last page, where the new row is.
        query = request.GET.copy()
        query.pop("page", None)
        query["entry_date"] = operation.date.isoformat()
        query["entry_kind"] = operation.kind
        return redirect(f"{request.path}?{query.urlencode()}#entry")

    def ledger(self, filters):
        """The filtered period: its rows with the desk's running balance (every operation moves it)."""
        desk_operations = self.desk.operations.all()
        shown = desk_operations.filter(date__gte=filters["date_from"], date__lte=filters["date_to"])
        if filters.get("kind"):
            shown = shown.filter(kind=filters["kind"])
        if filters.get("article"):
            shown = shown.filter(category__article=filters["article"])
        if filters.get("account"):
            shown = shown.filter(Q(account=filters["account"]) | Q(to_account=filters["account"]))
        if filters.get("region"):
            shown = shown.filter(counterparty__region=filters["region"])
        if filters.get("q"):
            query = filters["q"]
            shown = shown.filter(
                Q(note__icontains=query)
                | Q(category__name__icontains=query)
                | Q(counterparty__name__icontains=query)
                | Q(counterparty__inn__icontains=query)
                | Q(document_number__icontains=query)
            )
        return build_ledger(desk_operations, filters["date_from"], filters["date_to"], shown)

    def by_article(self, ledger) -> list[dict]:
        """The shown rows added up by kind and article, per account — where the period's money came from and went.
        Transfers between the desk's own accounts are internal and left out; cancelled rows don't count."""
        groups = {}
        for row in ledger.rows:
            operation = row.operation
            if operation.is_cancelled or operation.kind == Kind.TRANSFER:
                continue
            article = operation.category.article if operation.category_id else None
            key = (operation.kind, article.pk if article else None)
            group = groups.setdefault(key, {"kind": operation.kind, "article": article, "amounts": {}, "count": 0})
            group["count"] += 1
            for account, amount in {**row.income, **row.expense}.items():
                group["amounts"][account] = group["amounts"].get(account, Decimal(0)) + amount
        order = {Kind.INCOME: 0, Kind.EXPENSE: 1}
        return sorted(groups.values(), key=lambda group: (order.get(group["kind"], 2),
                                                          -sum(group["amounts"].values())))  # fmt: skip

    def export(self):
        """The filtered period as an .xlsx: the opening, every row with each account's in, out and balance, the
        totals and the closing — all rows, not one page."""
        from django.utils.translation import gettext

        _filter_form, filters = self.get_filters()
        ledger = self.ledger(filters)
        accounts = list(self.desk.account_choices)
        if filters.get("account"):
            accounts = [(value, label) for value, label in accounts if value == filters["account"]]
        headers = [gettext("Date"), gettext("Type"), gettext("Article"), gettext("Category"), gettext("Counterparty"),
                   gettext("Note"), gettext("Document no."), gettext("Status")]  # fmt: skip
        for _value, label in accounts:
            headers += [f"{label}: {gettext('in')}", f"{label}: {gettext('out')}", f"{label}: {gettext('balance')}"]
        first = len(headers) - 3 * len(accounts)
        blank = [""] * (first - 1)
        rows = [[gettext("Opening balance"), *blank]
                + [cell for value, _label in accounts for cell in ("", "", ledger.opening.get(value, 0))]]  # fmt: skip
        for row in ledger.rows:
            operation = row.operation
            category = operation.category
            rows.append([
                operation.date, operation.get_kind_display(), category.article.name if category else "",
                category.name if category else "", operation.counterparty.name if operation.counterparty_id else "",
                operation.note, operation.document_number,
                gettext("cancelled") if operation.is_cancelled else "",
                *[cell for value, _label in accounts
                  for cell in (row.income.get(value) or "", row.expense.get(value) or "", row.balance.get(value, 0))],
            ])  # fmt: skip
        rows.append([gettext("Total for the period"), *blank]
                    + [cell for value, _label in accounts for cell in (ledger.income_total.get(value, 0),
                                                                       ledger.expense_total.get(value, 0),
                                                                       ledger.closing.get(value, 0))])  # fmt: skip
        sheet = exports.Sheet(self.desk.name, headers, rows, money_columns=range(first, len(headers)))
        name = f"{self.desk.name} {filters['date_from']:%d.%m.%Y}-{filters['date_to']:%d.%m.%Y}.xlsx"
        return exports.xlsx_response(name, [sheet])

    def get_context_data(self, **kwargs):
        filter_form, filters = self.get_filters()
        ledger = self.ledger(filters)
        if self.desk.is_bank:
            kwargs.setdefault("upload_form", StatementUploadForm())
            kwargs["unclassified_count"] = bank.unclassified_counterparties().count()
            kwargs["corrections"] = _pending_corrections(self.request, self.desk)
            kwargs["asia_check"] = _asia_check(self.desk)

        # Pages of PAGE_SIZE rows, opening on the last (newest) one. Each page starts
        # with the balance carried over from the rows before it.
        paginator = Paginator(ledger.rows, self.PAGE_SIZE)
        page = paginator.get_page(self.request.GET.get("page") or paginator.num_pages)
        page_opening = page.object_list[0].balance_before if page.object_list else ledger.opening

        # Toolbar panels, the same on every desk: the entry form stays closed until its button
        # is pressed, and opens again only after an operation was just added or the form has errors.
        entry_form = kwargs.get("entry_form")
        active_filters = self.count_active_filters(filters)
        context = super().get_context_data(
            filter_form=filter_form,
            filters=filters,
            ledger=ledger,
            page=page,
            page_range=paginator.get_elided_page_range(page.number, on_each_side=2, on_ends=1),
            page_opening=page_opening,
            entry_open="entry_kind" in self.request.GET or bool(entry_form and entry_form.is_bound),
            active_filters=active_filters,
            filters_open=bool(active_filters) or not filter_form.is_valid(),
            periods=self.periods(filters),
            by_article=self.by_article(ledger),
            export_url=self.query(export="xlsx"),
            **kwargs,
        )
        # Every account's balance on top, each a link to its own operations; the table shows only the
        # chosen account's columns (a bank desk keeps five: main, block, USD, export, RUB).
        chosen = filters.get("account") or ""
        context["balance_accounts"] = [
            {**account, "active": account["value"] == chosen,
             "url": self.query(account=None if account["value"] == chosen else account["value"])}
            for account in context["accounts"]
        ]  # fmt: skip
        if chosen:
            context["accounts"] = [account for account in context["accounts"] if account["value"] == chosen]
        # More than three accounts (the bank) don't fit as a column each: one column, the account beside it.
        context["compact"] = len(context["accounts"]) > COMPACT_FROM
        return context

    def query(self, **changes) -> str:
        """This page's query string with ``changes`` applied (None removes a key), back on the last page."""
        query = self.request.GET.copy()
        for name in ("page", "entry_date", "entry_kind", *changes):
            query.pop(name, None)
        for name, value in changes.items():
            if value is not None:
                query[name] = value
        return f"?{query.urlencode()}" if query else "?"

    def periods(self, filters) -> list[dict]:
        """One-click periods for the toolbar: this month, last month, this quarter, this year, last year."""
        today = timezone.localdate()
        month = today.replace(day=1)
        last_month_end = month - datetime.timedelta(days=1)
        quarter = month.replace(month=(month.month - 1) // 3 * 3 + 1)
        spans = [
            (_("This month"), month, today),
            (_("Last month"), last_month_end.replace(day=1), last_month_end),
            (_("This quarter"), quarter, today),
            (_("This year"), today.replace(month=1, day=1), today),
            (_("Last year"), today.replace(year=today.year - 1, month=1, day=1),
             today.replace(year=today.year - 1, month=12, day=31)),
        ]  # fmt: skip
        return [
            {"label": label, "url": self.query(date_from=start.isoformat(), date_to=end.isoformat()),
             "active": (filters.get("date_from"), filters.get("date_to")) == (start, end)}
            for label, start, end in spans
        ]  # fmt: skip


class OperationUpdateView(PermissionMixin, DeskMixin, SuccessMessageMixin, UpdateView):
    permission_required = "cashbook.change_operation"
    template_name = "cashbook/operation_form.html"
    form_class = OperationForm
    success_message = _("Operation updated.")

    def get_queryset(self):
        return self.desk.operations.all()

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "desk": self.desk}

    def get_success_url(self):
        return safe_next(self.request, self.request.GET.get("next"), self.desk.get_absolute_url())

    def get_context_data(self, **kwargs):
        from finance_saber.production import periods

        until = periods.closed_until()
        locked = periods.message(until) if periods.is_closed(self.object.date, until) else ""
        return super().get_context_data(
            back_url=self.get_success_url(),
            currencies={str(account): currency for account, currency in ACCOUNT_CURRENCY.items()},
            locked=locked,
            source_label=_source_label(self.object.source),
            **kwargs,
        )


SOURCES = (  # where an operation came from, by its ``source`` prefix
    ("fin-kassa:", _("«Фин касса» import")),
    ("fin:", _("«Фин оборот» import")),
    ("bank", _("Bank statement")),
    ("correction", _("Correction")),
)


def _source_label(source: str) -> str:
    if not source:
        return ""
    return next((str(label) for prefix, label in SOURCES if source.startswith(prefix)), _("Import"))


@require_POST
@permission(view="cashbook.view_operation", change="cashbook.import_operations")
def upload_statement(request, desk):
    """Record a bank statement (.xlsx) on a bank desk; lines recorded before are skipped."""
    desk = get_object_or_404(CashDesk, slug=desk, is_active=True, kind="bank")
    form = StatementUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        for error in form.errors.get("file", []):
            messages.error(request, error)
        return redirect(desk)
    content = form.cleaned_data["file"].read()
    if bank_report.is_report(content):  # the bank's statement of all our accounts (an HTML table named .xls)
        return _record_bank_report(request, desk, content)
    form.cleaned_data["file"].seek(0)
    try:
        lines = bank.read_statement(form.cleaned_data["file"])
    except bank.StatementError as error:
        messages.error(request, _("Couldn't read the statement: %(error)s") % {"error": error})
        return redirect(desk)
    report = bank.record_lines(desk, lines, user=request.user)
    messages.success(
        request,
        _("Statement uploaded: %(created)s lines added, %(duplicates)s already recorded.")
        % {"created": report.created, "duplicates": report.duplicates},
    )
    if report.new_counterparties or report.unclassified:
        messages.warning(
            request,
            _("%(count)s new counterparties and %(lines)s lines need an article: see Counterparties.")
            % {"count": len(report.new_counterparties), "lines": report.unclassified},
        )
    # Show the period the statement covers.
    if lines:
        dates = [line.posted_at.date() for line in lines]
        query = f"?date_from={min(dates).isoformat()}&date_to={max(dates).isoformat()}"
        return redirect(desk.get_absolute_url() + query)
    return redirect(desk)


@require_POST
@permission(view="cashbook.view_operation", change="cashbook.import_operations")
def upload_fin_turnover(request, desk):
    """Load «Фин оборот» onto a bank desk: the sub-accounts and the months before the desk starts."""
    from . import fin_turnover

    desk = get_object_or_404(CashDesk, slug=desk, is_active=True, kind="bank")
    form = StatementUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        for error in form.errors.get("file", []):
            messages.error(request, error)
        return redirect(desk)
    try:
        workbook = fin_turnover.read(form.cleaned_data["file"])
    except fin_turnover.WorkbookError:
        messages.error(request, _("This isn't the «Фин оборот» workbook: it needs the sheets «Asia» and «Азия блок»."))
        return redirect(desk)
    result = fin_turnover.load(workbook, desk, user=request.user)
    fin_turnover.keep_rows(desk, workbook.rows.get(fin_turnover.MAIN_SHEET, []))  # for the live check below
    messages.success(request, _(
        "«Фин оборот» loaded: %(created)s operations added (%(transfers)s of them transfers between the bank's "
        "accounts), %(converted)s bank lines turned into the transfers they were, %(duplicates)s already there."
    ) % {"created": result.total, "transfers": result.created["transfers"], "converted": result.converted,
         "duplicates": result.duplicates})  # fmt: skip
    if result.rates:
        messages.info(request, _("Exchange rates from its sheet «Курс»: %(days)s days added or corrected.") % {
            "days": result.rates})  # fmt: skip
    if result.learned and result.learned.matched:
        messages.info(request, _(
            "The bank's lines filed by the codes of «Asia»: %(matched)s found, %(changed)s filed differently now; "
            "%(counterparties)s counterparties remember their category for the next statements."
        ) % {"matched": result.learned.matched, "changed": result.learned.changed,
             "counterparties": result.learned.counterparties})  # fmt: skip
        if result.learned.missing_companies:
            codes = ", ".join(str(code.normalize()) for code in sorted(result.learned.missing_companies))
            text = _("No company has these codes, their bank lines stay as they were: %(codes)s.")
            messages.warning(request, text % {"codes": codes})
    if result.main_months:
        months = ", ".join(formats.date_format(month, "F Y") for month in result.main_months)
        messages.info(request, _("The main account's earlier months were loaded too: %(months)s.") % {"months": months})
    if result.missing_codes:
        codes = ", ".join(str(code.normalize()) for code in sorted(result.missing_codes))
        messages.warning(request, _(
            "No company has these codes yet, so those rows have no partner: %(codes)s. Give the companies "
            "their code (Companies) and load the file again."
        ) % {"codes": codes})  # fmt: skip
    if result.unknown_codes:
        codes = ", ".join(str(code.normalize()) for code in sorted(result.unknown_codes))
        messages.warning(request, _("Codes that are no report line, filed as «Не распределено»: %(codes)s.") % {
            "codes": codes})  # fmt: skip
    for sheet, row, text in result.problems[:10]:
        messages.warning(request, f"{sheet} {row}: {text}" if sheet else text)
    if len(result.problems) > 10:
        messages.warning(request, _("…and %(count)s more rows to check.") % {"count": len(result.problems) - 10})
    return redirect(desk)


CORRECTIONS_KEY = "bank_corrections:%s"


def _pending_corrections(request, desk) -> list:
    """The last statement's accounts whose opening differs from the books': for the «Correct to the statement» card."""
    labels = dict(Account.choices)
    found = []
    for item in request.session.get(CORRECTIONS_KEY % desk.slug, []):
        opening, books = Decimal(item["opening"]), Decimal(item["books"])
        found.append({**item, "label": labels.get(item["account"], item["account"]),
                      "currency": ACCOUNT_CURRENCY.get(item["account"], ""), "first": parse_date(item["first"]),
                      "opening": opening, "books": books, "difference": opening - books})  # fmt: skip
    return found


ASIA_CHECK_ROWS = 300


def _asia_check(desk) -> dict | None:
    """The last «Фин оборот»'s «Asia» against the bank as it is now (fin_turnover.reconcile): None when they agree
    or nothing is kept."""
    from . import fin_turnover

    rows = fin_turnover.kept_rows(desk)
    if not rows:
        return None
    check = fin_turnover.reconcile(fin_turnover.Workbook(rows={fin_turnover.MAIN_SHEET: rows}, opening=None), desk)
    if not (check.differing or check.missing or check.extra):
        return None
    months = [{"month": month.month, "asia_in": month.asia_in, "bank_in": month.bank_in,
               "in": month.asia_in - month.bank_in, "asia_out": month.asia_out, "bank_out": month.bank_out,
               "out": month.asia_out - month.bank_out} for month in check.differing]  # fmt: skip
    for row in check.missing:
        row.code_text = format(row.code.normalize(), "f") if row.code is not None else ""
    return {"months": months, "missing": check.missing[:ASIA_CHECK_ROWS], "extra": check.extra[:ASIA_CHECK_ROWS],
            "missing_count": len(check.missing), "extra_count": len(check.extra), "shifted": len(check.shifted),
            "missing_total": sum((row.amount for row in check.missing), Decimal(0))}  # fmt: skip


@require_POST
@permission(view="cashbook.view_operation", change=("cashbook.add_operation", "cashbook.import_operations"))
def asia_fix(request, desk):
    """From the «Asia» and the bank card: add the «Asia» rows the bank lacks (one, or all), or hide the card."""
    from . import fin_turnover

    desk = get_object_or_404(CashDesk, slug=desk, is_active=True, kind="bank")
    if request.POST.get("hide"):
        fin_turnover.forget_rows(desk)
        return redirect(desk)
    rows = fin_turnover.kept_rows(desk)
    if not rows:
        messages.error(request, _("Load «Фин оборот» again: its «Asia» is no longer kept here."))
        return redirect(desk)
    check = fin_turnover.reconcile(fin_turnover.Workbook(rows={fin_turnover.MAIN_SHEET: rows}, opening=None), desk)
    wanted = check.missing
    if not request.POST.get("all"):
        numbers = {int(number) for number in request.POST.getlist("row") if number.isdigit()}
        wanted = [row for row in check.missing if row.number in numbers]
    if not wanted:
        messages.info(request, _("Nothing to add: the bank has those lines already."))
        return redirect(desk)
    added = fin_turnover.add_rows(desk, wanted, user=request.user)
    messages.success(request, _(
        "Added to the bank from «Asia»: %(created)s lines, filed by their codes; %(duplicates)s were there already."
    ) % {"created": added.created, "duplicates": added.duplicates})  # fmt: skip
    if added.closed:
        messages.warning(request, _(
            "%(count)s lines are in the closed period and were left out: the administrator reopens it to add them."
        ) % {"count": added.closed})  # fmt: skip
    return redirect(desk)


@require_POST
@permission(view="cashbook.view_operation", change=("cashbook.add_operation", "cashbook.import_operations"))
def correct_opening(request, desk):
    """Bring an account's balance before the last statement to the bank's opening: one «Корректировка остатка»
    entry (bank_report.correct_opening). Only what the uploaded statement said: the figures stay in the session."""
    desk = get_object_or_404(CashDesk, slug=desk, is_active=True, kind="bank")
    key = CORRECTIONS_KEY % desk.slug
    pending = request.session.get(key, [])
    if request.POST.get("dismiss"):
        request.session.pop(key, None)
        return redirect(desk)
    account = request.POST.get("account", "")
    item = next((item for item in pending if item["account"] == account), None)
    if item is None:
        messages.error(request, _("Upload the bank's statement again: its figures are no longer here."))
        return redirect(desk)
    first = parse_date(item["first"])
    done = bank_report.correct_opening(desk, account, first, Decimal(item["opening"]), user=request.user)
    request.session[key] = [other for other in pending if other is not item]
    label = dict(Account.choices).get(account, account)
    if done.operation is None:
        messages.info(request, _("%(account)s: the books agree with the bank already.") % {"account": label})
        return redirect(desk)
    text = _("%(account)s: corrected by %(amount)s %(currency)s on %(day)s («%(article)s»); the balance before "
             "%(first)s is the bank's now.")  # fmt: skip
    if done.moved:
        text = _("%(account)s: corrected by %(amount)s %(currency)s on %(day)s («%(article)s») — the days before are "
                 "closed, so the books agree with the bank from that day's end.")  # fmt: skip
    sign = "" if done.operation.kind == Kind.INCOME else "−"
    messages.success(request, text % {
        "account": label, "currency": ACCOUNT_CURRENCY.get(account, ""),
        "amount": sign + formats.number_format(done.operation.amount, 2, force_grouping=True),
        "day": formats.date_format(done.operation.date, "d.m.Y"), "first": formats.date_format(first, "d.m.Y"),
        "article": done.operation.category.article.name,
    })  # fmt: skip
    return redirect(desk)


def _record_bank_report(request, desk, content: bytes):
    """Record «ABS/Клиент-Банк»'s statement of all accounts and say how each account compares."""
    try:
        sections = bank_report.read(content)
    except bank_report.ReportError:
        messages.error(request, _("Couldn't read the statement: it has no account sections («Cчет: …»)."))
        return redirect(desk)
    result = bank_report.record(sections, desk, user=request.user)
    # The accounts whose opening differs from the bank's: offered a correction on the desk page (correct_opening).
    request.session[CORRECTIONS_KEY % desk.slug] = [
        {"account": check.account, "first": check.first.isoformat(), "opening": str(check.opening),
         "books": str(check.books_opening)}
        for check in result.checks if check.first and check.opening_difference
    ]  # fmt: skip
    messages.success(request, _(
        "Statement recorded: %(created)s operations added (%(transfers)s transfers and conversions), %(found)s "
        "were in the books already, %(converted)s expenses turned into the transfers they were."
    ) % {"created": result.total, "transfers": result.created["transfer"] + result.created["conversion"],
         "found": result.duplicates + result.adopted, "converted": result.converted})  # fmt: skip
    labels = dict(Account.choices)
    for check in result.checks:
        currency = ACCOUNT_CURRENCY[check.account]
        if check.ok:
            continue
        if not check.period_difference:
            messages.warning(request, _(
                "%(account)s: the statement's period matches; the gap of %(difference)s %(currency)s comes from "
                "before it (the books' opening is %(books)s, the bank's %(bank)s)."
            ) % {"account": labels[check.account], "currency": currency,
                 "difference": formats.number_format(check.difference, 2, force_grouping=True),
                 "books": formats.number_format(check.books_opening, 2, force_grouping=True),
                 "bank": formats.number_format(check.opening, 2, force_grouping=True)})  # fmt: skip
        else:
            messages.warning(request, _(
                "%(account)s: the books close at %(books)s, the bank at %(bank)s %(currency)s — %(earlier)s of it "
                "from before the statement's period, %(period)s within it."
            ) % {"account": labels[check.account], "currency": currency,
                 "books": formats.number_format(check.books_closing, 2, force_grouping=True),
                 "bank": formats.number_format(check.closing, 2, force_grouping=True),
                 "earlier": formats.number_format(check.opening_difference, 2, force_grouping=True),
                 "period": formats.number_format(check.period_difference, 2, force_grouping=True)})  # fmt: skip
    if result.extra:
        listed = "; ".join(
            f"{formats.date_format(operation.date, 'SHORT_DATE_FORMAT')} {operation.get_kind_display().lower()} "
            f"{formats.number_format(operation.amount, 2, force_grouping=True)} {operation.counterparty or ''}".strip()
            for operation in result.extra[:12]
        )
        messages.warning(request, _(
            "In the books but not in the bank's statement (a duplicate of an earlier upload, or a payment the bank "
            "didn't make) — check them and cancel what is wrong: %(listed)s%(more)s"
        ) % {"listed": listed, "more": "…" if len(result.extra) > 12 else ""})  # fmt: skip
    if result.skipped_accounts:
        numbers = ", ".join(f"{number} ({count})" for number, count in result.skipped_accounts)
        messages.warning(request, _("Accounts the bank desk doesn't keep, their lines left out: %(numbers)s.") % {
            "numbers": numbers})  # fmt: skip
    if result.unpaired:
        messages.warning(request, _(
            "%(count)s conversion lines without their other side: recorded under «Не распределено», check them."
        ) % {"count": len(result.unpaired)})  # fmt: skip
    if result.unclassified:
        messages.warning(request, _("%(lines)s lines need an article: see Counterparties.") % {
            "lines": result.unclassified})  # fmt: skip
    if result.dates:
        query = f"?date_from={min(result.dates).isoformat()}&date_to={max(result.dates).isoformat()}"
        return redirect(desk.get_absolute_url() + query)
    return redirect(desk)


@require_POST
@permission(view="cashbook.view_operation", change="cashbook.import_operations")
def upload_fin_kassa(request, desk):
    """Replace a month of a cash desk with the sheets «Касса» and «П-касса» of «Фин оборот»."""
    from . import fin_kassa, fin_turnover

    desk = get_object_or_404(CashDesk, slug=desk, is_active=True, kind="cash")
    from django.utils.dateparse import parse_date

    month = parse_date((request.POST.get("month") or "") + "-01")
    form = StatementUploadForm(request.POST, request.FILES)
    if month is None or not form.is_valid() or Account.CARD not in desk.accounts:
        messages.error(request, _("Choose the month and the «Фин оборот» workbook (.xlsx)."))
        return redirect(desk)
    try:
        rows, balances = fin_kassa.read(form.cleaned_data["file"], month)
    except fin_turnover.WorkbookError:
        text = _("This isn't the «Фин оборот» workbook: it needs the sheets «Касса» and «П-касса».")
        messages.error(request, text)
        return redirect(desk)
    result = fin_kassa.load(rows, balances, month, desk, user=request.user)
    messages.success(request, _(
        "%(month)s loaded from «Касса» and «П-касса»: %(created)s operations (%(exchanges)s exchanges, "
        "%(transfers)s transfers between cash and card); %(duplicates)s that were there and the file repeats "
        "removed as duplicates."
    ) % {"month": formats.date_format(month, "F Y"), "created": result.total, "exchanges": result.created["exchange"],
         "transfers": result.created["transfer"], "duplicates": result.duplicates})  # fmt: skip
    if result.cancelled:
        text = _(
            "%(count)s operations that were there aren't in the file: kept cancelled (struck through), check them."
        )
        messages.warning(request, text % {"count": result.cancelled})
    labels = dict(Account.choices)
    for account, in_file, books in result.checks:
        if in_file != books:
            text = _("%(account)s at the month's end: the workbook %(workbook)s, the books %(books)s.")
            messages.warning(request, text % {
                "account": labels[account], "workbook": formats.number_format(in_file, 2, force_grouping=True),
                "books": formats.number_format(books, 2, force_grouping=True)})  # fmt: skip
    if result.unpaired:
        listed = "; ".join(f"{formats.date_format(row.date, 'SHORT_DATE_FORMAT')} {row.sheet} {row.note[:40]}"
                           for row in result.unpaired[:8])  # fmt: skip
        text = _("Transfer rows without their other side, recorded as income or expense: %(rows)s.")
        messages.warning(request, text % {"rows": listed})
    first = month.replace(day=1)
    last = (first + datetime.timedelta(days=32)).replace(day=1) - datetime.timedelta(days=1)
    return redirect(f"{desk.get_absolute_url()}?date_from={first.isoformat()}&date_to={last.isoformat()}")


# Session key holding the token of the workbook checked on the import page.
WORKBOOK_SESSION_KEY = "cashbook_workbook"


@permission(view="cashbook.import_operations")
def workbook_import(request):
    """Import the finance workbook (Situation.xlsx) into every cash desk at once.

    "Check" reads the uploaded workbook and shows, desk by desk, what would be
    added, without saving; the file waits in the temp folder. "Import" then
    imports that same file: desks without errors get their new rows and lines,
    and the user decides whether bank counterparties not in the app yet are added.
    """
    can_add = request.user.has_perm("cashbook.add_counterparty")
    upload_form = WorkbookUploadForm()
    confirm_form = WorkbookImportForm(can_add_counterparties=can_add)
    preview = result = None

    if request.method == "POST" and "import" in request.POST:
        token = request.session.get(WORKBOOK_SESSION_KEY)
        data = workbook.load(token)
        if data is None:
            messages.error(request, _("The checked workbook is no longer here. Upload it and check it again."))
            return redirect("cashbook:workbook_import")
        confirm_form = WorkbookImportForm(request.POST, can_add_counterparties=can_add)
        if confirm_form.is_valid():
            result = workbook.import_workbook(
                data,
                request.user,
                add_counterparties=confirm_form.add_counterparties,
                update_changed=confirm_form.cleaned_data["update_changed"],
            )
            workbook.discard(token)
            del request.session[WORKBOOK_SESSION_KEY]
            if result.has_errors:
                messages.warning(request, _("Imported, except the sections with errors below."))
            else:
                messages.success(request, _("Workbook imported."))
    elif request.method == "POST":
        upload_form = WorkbookUploadForm(request.POST, request.FILES)
        if upload_form.is_valid():
            data = upload_form.cleaned_data["file"].read()
            workbook.discard(request.session.pop(WORKBOOK_SESSION_KEY, None))
            preview = workbook.import_workbook(data, request.user, dry_run=True)
            if preview.has_new:  # keep the file for the "Import" click; otherwise there is nothing to import
                request.session[WORKBOOK_SESSION_KEY] = workbook.keep(data)

    return render(
        request,
        "cashbook/workbook_import.html",
        {
            "upload_form": upload_form,
            "confirm_form": confirm_form,
            "preview": preview,
            "result": result,
            "report": result or preview,
            "sheets": [*importer.SHEETS_BY_DESK.values(), bank.WORKBOOK_SHEET],
        },
    )


@require_POST
@permission(view="cashbook.view_operation", change="cashbook.cancel_operation")
def toggle_cancelled(request, desk, pk):
    """Cancel an operation (or restore a cancelled one). Operations are never deleted."""
    operation = get_object_or_404(Operation, desk__slug=desk, pk=pk)
    operation.is_cancelled = not operation.is_cancelled
    operation.save(update_fields=["is_cancelled", "updated_at"])
    if operation.is_cancelled:
        messages.success(request, _("Operation cancelled. It no longer counts towards the balance."))
    else:
        messages.success(request, _("Operation restored."))
    return redirect(safe_next(request, request.POST.get("next"), operation.desk.get_absolute_url()))


class HandbookView(PermissionMixin, ListView):
    """Articles grouped by type, each with its categories."""

    template_name = "cashbook/handbook.html"
    permission_required = "cashbook.view_article"
    context_object_name = "articles"

    def get_queryset(self):
        return Article.objects.prefetch_related(
            Prefetch("categories", queryset=Category.objects.select_related("report_line").order_by("name")), "desks"
        )

    def get_context_data(self, **kwargs):
        groups = {kind: [] for kind in ArticleKind}
        for article in self.object_list:
            groups[ArticleKind(article.kind)].append(article)
        return super().get_context_data(groups=groups.items(), **kwargs)


class HandbookFormMixin(PermissionMixin, SuccessMessageMixin):
    template_name = "cashbook/handbook_form.html"
    success_url = reverse_lazy("cashbook:handbook")
    success_message = _("Saved.")


class ArticleCreateView(HandbookFormMixin, CreateView):
    permission_required = "cashbook.add_article"
    model = Article
    form_class = ArticleForm
    extra_context = {"title": _("New article")}


class ArticleUpdateView(HandbookFormMixin, UpdateView):
    permission_required = "cashbook.change_article"
    model = Article
    form_class = ArticleForm
    extra_context = {"title": _("Edit article")}


class CategoryCreateView(HandbookFormMixin, CreateView):
    permission_required = "cashbook.add_category"
    model = Category
    form_class = CategoryForm
    extra_context = {"title": _("New category")}

    def get_initial(self):
        return {"article": self.request.GET.get("article")}


class CategoryUpdateView(HandbookFormMixin, UpdateView):
    permission_required = "cashbook.change_category"
    model = Category
    form_class = CategoryForm
    extra_context = {"title": _("Edit category")}


HANDBOOK_PERMISSIONS = (
    "cashbook.add_article",
    "cashbook.change_article",
    "cashbook.add_category",
    "cashbook.change_category",
    "cashbook.add_region",
    "cashbook.change_region",
    "cashbook.add_counterparty",
    "cashbook.change_counterparty",
)


@permission(view=HANDBOOK_PERMISSIONS)
def handbook_import(request):
    """Load articles, categories, regions and counterparties from Excel, e.g. into a new server's empty database."""
    seed_files = [
        {"kind": kind, "path": path, "name": _(name), "size": path.stat().st_size,
         "modified": datetime.datetime.fromtimestamp(path.stat().st_mtime, tz=datetime.UTC)}
        for kind, (_file, name) in exports.SEED_FILES.items()
        if (path := exports.seed_path(kind)).is_file()
    ]  # fmt: skip
    using_seed = request.method == "POST" and "use_seed" in request.POST
    form = HandbookUploadForm(None if using_seed else request.POST or None, request.FILES or None)
    report = None
    try:
        if using_seed:
            # The project's files: the handbook, then the counterparties that refer to its articles.
            report = handbooks.load_files([file["path"] for file in seed_files], dry_run="dry_run" in request.POST)
        elif request.method == "POST" and form.is_valid():
            report = handbooks.load_handbooks(form.cleaned_data["file"], dry_run=form.cleaned_data["dry_run"])
    except handbooks.HandbookError as error:
        if using_seed:
            messages.error(request, str(error))
        else:
            form.add_error("file", str(error))
    if report is not None:
        if report.errors:
            messages.error(request, _("Nothing was saved: correct the rows listed below and upload again."))
        elif report.saved:
            messages.success(request, _("Handbooks loaded."))
        else:
            messages.info(request, _("Checked: nothing was saved. Untick “Only check” to load."))
    return render(
        request,
        "cashbook/handbook_import.html",
        {
            "form": form,
            "report": report,
            "seed_files": seed_files,
            "seed_dry_run": not using_seed or "dry_run" in request.POST,
        },
    )


def missing_seed(request, back):
    messages.error(request, _("The project has no such file yet. Write it with: manage.py export_handbooks --seed"))
    return redirect(back)


@permission(view="cashbook.view_article")
def handbook_seed(request):
    """The project's handbook file (cashbook/seed/), e.g. to load into a new server."""
    return exports.seed_response("handbook") or missing_seed(request, "cashbook:handbook")


@permission(view="cashbook.view_counterparty")
def counterparty_seed(request):
    """The project's counterparties file (cashbook/seed/), e.g. to load into a new server."""
    return exports.seed_response("counterparties") or missing_seed(request, "cashbook:counterparties")


def filter_counterparties(counterparties, params):
    """The counterparties list's filters (search, status, region), shared by the page and its Excel download."""
    query = params.get("q", "").strip()
    if query:
        counterparties = counterparties.filter(
            Q(name__icontains=query) | Q(inn__icontains=query) | Q(account_number__icontains=query)
        )
    if params.get("status") == "unclassified":
        counterparties = counterparties.filter(pk__in=bank.unclassified_counterparties())
    if params.get("region", "").isdigit():
        counterparties = counterparties.filter(region_id=params["region"])
    if params.get("company") == "none":
        counterparties = counterparties.filter(company__isnull=True)
    elif params.get("company", "").isdigit():
        counterparties = counterparties.filter(company_id=params["company"])
    return counterparties.order_by(F("article").asc(nulls_first=True), "name")


@require_POST
@permission(change=HANDBOOK_PERMISSIONS)
def counterparty_import(request):
    """Create counterparties (with their article and region) from Excel, from the Counterparties page.

    Takes the finance workbook (its "Handbook" sheet) or a counterparties / handbook download, see handbooks.py.
    """
    form = HandbookUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        for error in form.errors.get("file", []):
            messages.error(request, error)
        return redirect("cashbook:counterparties")
    try:
        report = handbooks.load_handbooks(form.cleaned_data["file"], dry_run=form.cleaned_data["dry_run"])
    except handbooks.HandbookError as error:
        messages.error(request, str(error))
        return redirect("cashbook:counterparties")

    summary = "; ".join(
        _("%(label)s: %(created)s new, %(updated)s changed, %(unchanged)s unchanged")
        % {"label": label, "created": created, "updated": updated, "unchanged": unchanged}
        for label, created, updated, unchanged in report.rows()
    )
    if report.errors:
        shown = " ".join(report.errors[:10]) + (" …" if len(report.errors) > 10 else "")
        messages.error(request, _("Nothing was saved: %(errors)s") % {"errors": shown})
    elif report.saved:
        messages.success(request, _("Loaded from «%(sheets)s». %(summary)s.") % {
            "sheets": "», «".join(report.sheets), "summary": summary,
        })  # fmt: skip
    else:
        messages.info(request, _("Checked «%(sheets)s», nothing was saved. %(summary)s.") % {
            "sheets": "», «".join(report.sheets), "summary": summary,
        })  # fmt: skip
    for warning in report.warnings:
        messages.warning(request, warning)
    return redirect("cashbook:counterparties")


@permission(view="cashbook.view_counterparty")
def counterparty_export(request):
    """The counterparties list as an .xlsx file, with the filters currently applied on the page."""
    counterparties = filter_counterparties(Counterparty.objects.all(), request.GET)
    return exports.xlsx_response(
        exports.dated_filename(_("Counterparties")),
        [exports.counterparty_sheet(counterparties), exports.region_sheet()],
    )


@permission(view="cashbook.view_article")
def handbook_export(request):
    """The handbook (articles and their categories) as an .xlsx file."""
    return exports.xlsx_response(exports.dated_filename(_("Handbook")), exports.handbook_sheets())


class CounterpartyListView(PermissionMixin, ListView):
    """Bank counterparties with their article and region; unclassified ones first."""

    template_name = "cashbook/counterparty_list.html"
    permission_required = "cashbook.view_counterparty"
    context_object_name = "counterparties"
    paginate_by = 20

    def get_queryset(self):
        counterparties = Counterparty.objects.select_related("article", "region", "company").annotate(
            lines=Count("operations")
        )
        return filter_counterparties(counterparties, self.request.GET)

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            # Explicit order: Meta.ordering doesn't apply to aggregate (GROUP BY) queries.
            regions=Region.objects.annotate(counterparty_count=Count("counterparties")).order_by("name"),
            companies=Company.objects.order_by("name"),
            unclassified_count=bank.unclassified_counterparties().count(),
            upload_form=HandbookUploadForm(initial={"dry_run": False}),
            **kwargs,
        )


class CounterpartyFormMixin(PermissionMixin, SuccessMessageMixin):
    model = Counterparty
    form_class = CounterpartyForm
    template_name = "cashbook/handbook_form.html"
    success_message = _("Saved.")

    def get_success_url(self):
        return safe_next(self.request, self.request.GET.get("next"), reverse("cashbook:counterparties"))

    def form_valid(self, form):
        response = super().form_valid(form)
        if form.cleaned_data.get("apply_to_existing"):
            changed = bank.reclassify(self.object)
            if changed:
                messages.info(self.request, _("%(count)s bank lines re-filed.") % {"count": changed})
        return response


class CounterpartyCreateView(CounterpartyFormMixin, CreateView):
    permission_required = "cashbook.add_counterparty"
    extra_context = {"title": _("New counterparty"), "section_url": reverse_lazy("cashbook:counterparties")}


class CounterpartyUpdateView(CounterpartyFormMixin, UpdateView):
    permission_required = "cashbook.change_counterparty"
    extra_context = {"title": _("Edit counterparty"), "section_url": reverse_lazy("cashbook:counterparties")}


def _is_code(text: str) -> bool:
    """A «Фин оборот» code typed in the search: 82, 89.1."""
    try:
        Decimal(text.replace(",", "."))
    except InvalidOperation:
        return False
    return text.replace(",", ".").replace(".", "", 1).isdigit()


def filter_companies(companies, params):
    """Narrow companies by the list's filters: search, head companies or filials, region, category."""
    if query := params.get("q", "").strip():
        found = (
            Q(name__icontains=query) | Q(short_name__icontains=query) | Q(inn__icontains=query)
            | Q(smartup_id=query) | Q(phone__icontains=query) | Q(address__icontains=query)
        )  # fmt: skip
        if _is_code(query):  # a «Фин оборот» code: 82, 89.1
            found |= Q(report_code=Decimal(query.replace(",", ".")))
        companies = companies.filter(found)
    show = params.get("show", "" if query else "heads")
    if show == "heads":
        companies = companies.filter(parent__isnull=True)
    elif show == "filials":
        companies = companies.filter(parent__isnull=False)
    elif show == "waiting":
        companies = companies.filter(parent__isnull=True).exclude(smartup_owner_id="")
    if params.get("region") == "none":
        companies = companies.filter(region__isnull=True)
    elif params.get("region", "").isdigit():
        companies = companies.filter(region_id=params["region"])
    if category := params.get("category"):
        companies = companies.filter(category=category)
    return companies


class CompanyListView(PermissionMixin, ListView):
    """Companies, ours first: head companies with their filial and bank account counts (search finds filials too)."""

    template_name = "cashbook/companies.html"
    permission_required = "cashbook.view_company"
    context_object_name = "companies"
    paginate_by = 50

    def get_queryset(self):
        companies = (
            Company.objects.select_related("region", "parent")
            .annotate(
                filial_count=Count("filials", distinct=True),
                account_count=Count("accounts", distinct=True) + Count("bank_accounts", distinct=True),
            )
            .order_by("-is_own", "name")
        )
        return filter_companies(companies, self.request.GET)

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            show=self.request.GET.get("show", "" if self.request.GET.get("q") else "heads"),
            regions=Region.objects.order_by("name"),
            categories=Company.objects.exclude(category="").order_by("category").values_list("category", flat=True)
            .distinct(),
            total=Company.objects.count(),
            head_count=Company.objects.heads().count(),
            waiting_count=Company.objects.heads().exclude(smartup_owner_id="").count(),
            unconnected_count=Counterparty.objects.filter(company__isnull=True).count(),
            **kwargs,
        )  # fmt: skip


class CompanyDetailView(PermissionMixin, DetailView):
    """One company: its details, head company and filials, bank requisites and bank-statement accounts."""

    template_name = "cashbook/company_detail.html"
    permission_required = "cashbook.view_company"
    context_object_name = "company"
    queryset = Company.objects.select_related("region", "parent__parent")

    def get_context_data(self, **kwargs):
        company = self.object
        filials = company.filials.select_related("region").annotate(filial_count=Count("filials")).order_by("name")
        chain, head = [], company.parent
        while head is not None and head not in chain:  # its head company, that one's head, ...
            chain.insert(0, head)
            head = head.parent
        return super().get_context_data(
            chain=chain,
            filials=filials,
            requisites=company.bank_accounts.all(),
            accounts=company.accounts.annotate(lines=Count("operations")).order_by("name"),
            **kwargs,
        )


@permission(view="cashbook.view_company")
def companies_export(request):
    """The companies, their filials and bank accounts as an .xlsx file (see company_files.py)."""
    return exports.xlsx_response(exports.dated_filename(_("Companies")), [company_files.companies_sheet()])


@permission(view="cashbook.view_company")
def companies_seed(request):
    """The project's companies file (cashbook/seed/companies.xlsx), e.g. to load into a new server."""
    if response := company_files.seed_response():
        return response
    messages.error(request, _("The project has no such file yet. Write it with: manage.py export_companies --seed"))
    return redirect("cashbook:companies")


@require_POST
@permission(view="cashbook.view_company", change="cashbook.change_company")
def company_codes_import(request):
    """Give companies their «Фин оборот» code from that workbook: by INN, else by name (company_codes.py)."""
    import openpyxl

    from . import company_codes
    from .forms import MAX_WORKBOOK_SIZE

    upload = request.FILES.get("file")
    if upload is None or not upload.name.lower().endswith(".xlsx") or upload.size > MAX_WORKBOOK_SIZE:
        messages.error(request, _("Choose the «Фин оборот» workbook as an .xlsx file (20 MB at most)."))
        return redirect("cashbook:companies")
    try:
        workbook = openpyxl.load_workbook(upload, data_only=True, read_only=True)
    except Exception:  # not a workbook openpyxl can read
        messages.error(request, _("This file can't be read as an Excel workbook."))
        return redirect("cashbook:companies")
    result = company_codes.load(workbook)
    messages.success(request, _(
        "Codes loaded: %(inn)s companies by INN, %(name)s by name; %(kept)s kept their code."
    ) % {"inn": len(result.by_inn), "name": len(result.by_name), "kept": len(result.kept)})  # fmt: skip
    if result.not_found:
        names = ", ".join(f"{name} ({code})" for name, code in result.not_found[:15])
        messages.warning(request, _("Not found among the companies, give them a code by hand: %(names)s") % {
            "names": names + ("…" if len(result.not_found) > 15 else "")})  # fmt: skip
    return redirect("cashbook:companies")


@require_POST
@permission(change=("cashbook.change_company", "cashbook.change_counterparty"))
def companies_import(request):
    """Create or update companies and filials from Excel (an upload, or the project's file), with their accounts."""
    if "seed" in request.POST:
        if not company_files.SEED_PATH.is_file():
            messages.error(
                request, _("The project has no such file yet. Write it with: manage.py export_companies --seed")
            )
            return redirect("cashbook:companies")
        file, dry_run = company_files.SEED_PATH, "dry_run" in request.POST
    else:
        form = HandbookUploadForm(request.POST, request.FILES)
        if not form.is_valid():
            for error in form.errors.get("file", []):
                messages.error(request, error)
            return redirect("cashbook:companies")
        file, dry_run = form.cleaned_data["file"], form.cleaned_data["dry_run"]
    try:
        report = company_files.load_companies(file, dry_run=dry_run)
    except handbooks.HandbookError as error:
        messages.error(request, str(error))
        return redirect("cashbook:companies")
    if report.errors:
        shown = " ".join(report.errors[:10]) + (" …" if len(report.errors) > 10 else "")
        messages.error(request, _("Nothing was saved: %(errors)s") % {"errors": shown})
        return redirect("cashbook:companies")
    counts = {
        "created": report.created, "updated": report.updated, "filials": report.filials,
        "requisites": report.requisites, "linked": report.linked,
    }  # fmt: skip
    if report.saved:
        messages.success(
            request,
            _(
                "Loaded: %(created)s companies created, %(updated)s updated, %(filials)s put under their head "
                "company; %(requisites)s bank requisites added, %(linked)s bank accounts connected."
            ) % counts,
        )  # fmt: skip
    else:
        messages.info(
            request,
            _(
                "Checked, nothing was saved: %(created)s companies to create, %(updated)s to update, %(filials)s to "
                "put under their head company; %(requisites)s bank requisites to add, %(linked)s bank accounts to "
                "connect."
            ) % counts,
        )  # fmt: skip
    if report.waiting:
        messages.warning(
            request,
            _(
                "Some filials' head companies aren't in the file (SmartUp ID %(ids)s). They are kept as they are and "
                "put under their head company when a file with it is loaded."
            ) % {"ids": ", ".join(sorted(report.waiting))},
        )  # fmt: skip
    return redirect("cashbook:companies")


class CompanyFormMixin(PermissionMixin):
    """The company form with its bank requisites (an inline formset)."""

    model = Company
    form_class = CompanyForm
    template_name = "cashbook/company_form.html"

    def get_context_data(self, **kwargs):
        kwargs.setdefault("requisites", CompanyBankAccountFormSet(instance=self.object, prefix="requisites"))
        return super().get_context_data(section_url=reverse("cashbook:companies"), **kwargs)

    def get_initial(self):
        # "New filial" on a company's page: /companies/add/?parent=<pk>
        initial = super().get_initial()
        if self.request.GET.get("parent", "").isdigit():
            initial["parent"] = self.request.GET["parent"]
        return initial

    def form_valid(self, form):
        requisites = CompanyBankAccountFormSet(self.request.POST, instance=form.instance, prefix="requisites")
        if not requisites.is_valid():
            return self.render_to_response(self.get_context_data(form=form, requisites=requisites))
        self.object = form.save()
        requisites.instance = self.object
        requisites.save()
        messages.success(self.request, _("Saved."))
        return redirect(self.object)

    def form_invalid(self, form):
        requisites = CompanyBankAccountFormSet(self.request.POST, instance=form.instance, prefix="requisites")
        return self.render_to_response(self.get_context_data(form=form, requisites=requisites))


class CompanyCreateView(CompanyFormMixin, CreateView):
    permission_required = "cashbook.add_company"
    extra_context = {"title": _("New company")}


class CompanyUpdateView(CompanyFormMixin, UpdateView):
    permission_required = "cashbook.change_company"
    extra_context = {"title": _("Edit company")}


class RegionFormMixin(PermissionMixin, SuccessMessageMixin):
    model = Region
    form_class = RegionForm
    template_name = "cashbook/handbook_form.html"
    success_url = reverse_lazy("cashbook:counterparties")
    success_message = _("Saved.")


class RegionCreateView(RegionFormMixin, CreateView):
    permission_required = "cashbook.add_region"
    extra_context = {"title": _("New region"), "section_url": reverse_lazy("cashbook:counterparties")}


@permission(view="cashbook.view_region")
def region_page(request, pk):
    """A region through time: its counterparties on a day (today by default), who came into it and left and when,
    and who was in charge of it (cashbook/regions.py)."""
    from . import regions
    from .models import RegionManager

    region = get_object_or_404(Region, pk=pk)
    day = parse_date(request.GET.get("date") or "") or timezone.localdate()
    from finance_saber.planning import debts

    managers = list(RegionManager.objects.filter(region=region).select_related("manager").order_by("-valid_from"))
    owed, _nowhere = debts.by_region(min(day, timezone.localdate()))
    firms = owed[region.pk].firms if region.pk in owed else []
    return render(request, "cashbook/region.html", {
        "region": region, "day": day, "members": regions.members(region, day), "changes": regions.changes(region),
        "managers": managers, "manager_now": regions.manager_at(regions.manager_history([region.pk]), region, day),
        "status": region.status_on(day), "firms": firms, "owed": sum((firm.debt for firm in firms), debts.ZERO),
        "shipped_closing": debts.shipped_while_closing(region),
    })  # fmt: skip


class RegionUpdateView(RegionFormMixin, UpdateView):
    permission_required = "cashbook.change_region"
    extra_context = {"title": _("Edit region"), "section_url": reverse_lazy("cashbook:counterparties")}
