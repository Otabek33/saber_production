"""The «ОС» register month to month: each month opens with the previous one's closing.

* A month with its own register (loaded from the workbook's «ОС», FixedAssetLine) is **stored**. When it is saved,
  the next month's stored register opens with its closing (``sync_next``) — unless that month is closed.
* A month after the last stored one has none of its own: it is **carried** — every asset opens at the previous
  month's closing, nothing comes in or goes out, and depreciation goes on (by its useful life, else as last month,
  never more than is left). Finance can keep it as the month's own register (``keep``), to load or change it.
* A month before the first stored one (before the system) is shown **from the next month**: it ends where the next
  month opens; its own movements aren't in the system.

Assets are matched by name and, for a name used twice (several «Паддон» lots), by its order among them.
"""

import datetime
from decimal import ROUND_HALF_UP, Decimal

ZERO = Decimal(0)
CENT = Decimal("0.01")
STORED, CARRIED, FROM_NEXT = "stored", "carried", "from_next"
LOOK_BACK = 24  # months a register is carried forward at most


def _previous(month: datetime.date) -> datetime.date:
    return (month - datetime.timedelta(days=1)).replace(day=1)


def _next(month: datetime.date) -> datetime.date:
    return (month + datetime.timedelta(days=32)).replace(day=1)


def stored(month: datetime.date) -> list:
    from .models import FixedAssetLine

    return list(FixedAssetLine.objects.filter(month=month).select_related("paid_from"))


def _keys(lines) -> dict:
    """{(name, n): line}: the n-th asset of that name, in the register's order."""
    seen, found = {}, {}
    for line in sorted(lines, key=lambda line: (line.position, line.pk or 0)):
        name = " ".join(line.name.split()).casefold()
        seen[name] = seen.get(name, 0) + 1
        found[(name, seen[name])] = line
    return found


def _carry(previous: list, month: datetime.date) -> list:
    """The previous month's assets opening this one at their closing, with nothing coming in or going out."""
    from .models import FixedAssetLine

    lines = []
    for old in previous:
        closing = Decimal(old.closing).quantize(CENT, ROUND_HALF_UP)
        quantity = old.closing_quantity
        if not closing and not quantity:
            continue  # written off: not carried
        # Straight-line: the same monthly charge as before — the initial cost (or what it stood at when its life
        # was set) ÷ the life, not what is left ÷ the life.
        cost = old.cost if old.cost is not None or not old.useful_life else Decimal(old.opening) + Decimal(old.added)
        line = FixedAssetLine(
            month=month, position=old.position, name=old.name, unit=old.unit, opening_quantity=quantity,
            opening_price=Decimal(old.closing_price) if quantity else ZERO, opening=closing, cost=cost,
            useful_life=old.useful_life, sheet_depreciation=min(old.depreciation, closing),
        )  # fmt: skip
        line.work_out_depreciation()
        line.depreciation = min(line.depreciation, closing)
        lines.append(line)
    return lines


def _backward(month: datetime.date, depth: int = 0) -> list | None:
    """The month's register, stored or carried from the months before it; None before the first stored one."""
    own = stored(month)
    if own:
        return own
    if depth >= LOOK_BACK:
        return None
    previous = _backward(_previous(month), depth + 1)
    return _carry(previous, month) if previous else None


def register(month: datetime.date) -> tuple[list, str | None]:
    """(the month's assets, where they come from: STORED, CARRIED, FROM_NEXT, or None when there is nothing)."""
    from django.utils import timezone

    from .models import FixedAssetLine

    month = month.replace(day=1)
    own = stored(month)
    if own:
        return own, STORED
    if month <= timezone.localdate().replace(day=1):
        previous = _backward(_previous(month))
        if previous:
            return _carry(previous, month), CARRIED
    following = stored(_next(month))
    if following:  # before the system: it ends where the next month opens
        lines = [
            FixedAssetLine(month=month, position=line.position, name=line.name, unit=line.unit,
                           opening_quantity=line.opening_quantity, opening_price=line.opening_price,
                           opening=line.opening, cost=line.cost, useful_life=line.useful_life)
            for line in following
        ]  # fmt: skip
        return lines, FROM_NEXT
    return [], None


def totals(lines: list) -> dict:
    return {name: sum((Decimal(getattr(line, name)) for line in lines), ZERO)
            for name in ("opening", "added", "disposed", "depreciation", "closing")}  # fmt: skip


def previous_closing(month: datetime.date) -> list | None:
    """The previous month's assets (stored or carried) — what this month should open with — or None."""
    return _backward(_previous(month.replace(day=1)))


def opening_differences(month: datetime.date, lines: list) -> list:
    """[(line, the previous month's closing)] where a stored month doesn't open at the previous month's closing."""
    previous = previous_closing(month)
    if not previous:
        return []
    before = _keys(previous)
    found = []
    for key, line in _keys(lines).items():
        old = before.get(key)
        closing = Decimal(old.closing).quantize(CENT, ROUND_HALF_UP) if old is not None else ZERO
        if abs(Decimal(line.opening) - closing) >= CENT:
            found.append((line, closing))
    return found


def sync_next(month: datetime.date) -> int:
    """After the month's register changed: the next month's stored register opens with its closing (each asset by
    name), its depreciation worked out again. A closed next month is left as it is. Returns the assets changed."""
    from finance_saber.production import periods

    following = _next(month.replace(day=1))
    target = stored(following)
    if not target or periods.is_closed(following):
        return 0
    source = _keys(stored(month))
    if not source:
        return 0
    changed = 0
    for key, line in _keys(target).items():
        old = source.get(key)
        if old is None:
            continue
        closing = Decimal(old.closing).quantize(CENT, ROUND_HALF_UP)
        quantity, price = old.closing_quantity, Decimal(old.closing_price) if old.closing_quantity else ZERO
        if (line.opening, line.opening_quantity) != (closing, quantity):
            line.opening, line.opening_quantity, line.opening_price = closing, quantity, price
            line.work_out_depreciation()
            line.save(update_fields=["opening", "opening_quantity", "opening_price", "depreciation"])
            changed += 1
    if changed:
        sync_next(following)
    return changed


def keep(month: datetime.date) -> int:
    """Keep a carried month as its own register (to load or change it). Returns the assets kept."""
    from finance_saber.production import periods

    from .models import FixedAssetLine

    lines, source = register(month)
    if source != CARRIED:
        return 0
    periods.check(month)  # bulk_create sends no signals: a closed month is refused here
    FixedAssetLine.objects.bulk_create(lines)
    return len(lines)
