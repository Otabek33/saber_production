"""Regions through time: which region a counterparty was in, and who was in charge of a region, on any day.

Both are dated histories (CounterpartyRegion, RegionManager) written whenever a counterparty's region or a region's
manager changes (their models' ``save``), today's assignments recorded as «from the beginning». Collections credit a
receipt to the region its payer was in on its day, and a week to the manager in charge then — so a move or a new
manager changes what comes after it, never a week gone.
"""

import bisect
import datetime
from collections import defaultdict
from dataclasses import dataclass

from .models import CounterpartyRegion, RegionManager


def region_history(counterparty_ids=None) -> dict:
    """{counterparty id: ([valid_from…], [region id…])} in date order."""
    rows = CounterpartyRegion.objects.order_by("counterparty_id", "valid_from")
    if counterparty_ids is not None:
        rows = rows.filter(counterparty_id__in=counterparty_ids)
    found = defaultdict(lambda: ([], []))
    for counterparty_id, valid_from, region_id in rows.values_list("counterparty_id", "valid_from", "region_id"):
        found[counterparty_id][0].append(valid_from)
        found[counterparty_id][1].append(region_id)
    return found


def region_at(history: dict, counterparty_id, day: datetime.date, current=None):
    """The region a counterparty was in on ``day`` (None: none); one with no history: its region now."""
    if counterparty_id not in history:
        return current
    dates, regions = history[counterparty_id]
    index = bisect.bisect_right(dates, day) - 1
    return regions[index] if index >= 0 else None


def manager_history(region_ids=None) -> dict:
    """{region id: ([valid_from…], [manager name…])} in date order."""
    rows = RegionManager.objects.select_related("manager").order_by("region_id", "valid_from")
    if region_ids is not None:
        rows = rows.filter(region_id__in=region_ids)
    found = defaultdict(lambda: ([], []))
    for row in rows:
        found[row.region_id][0].append(row.valid_from)
        found[row.region_id][1].append(row.manager.name if row.manager else "")
    return found


def manager_at(history: dict, region, day: datetime.date) -> str:
    """Who was in charge of ``region`` on ``day``; a region with no history: its manager now."""
    if region.pk not in history:
        return region.manager
    dates, names = history[region.pk]
    index = bisect.bisect_right(dates, day) - 1
    return names[index] if index >= 0 else ""


@dataclass
class Change:
    date: datetime.date
    counterparty: object
    joined: bool  # True: came into the region; False: left it
    other: object  # the region it came from or went to (None: none)


def members(region, day: datetime.date) -> list:
    """[(counterparty, in it since)] of ``region`` on ``day``, by name."""
    from .models import Counterparty

    history = region_history()
    found = []
    ids = set(CounterpartyRegion.objects.filter(region=region).values_list("counterparty_id", flat=True))
    ids |= set(Counterparty.objects.filter(region=region).values_list("pk", flat=True))
    counterparties = Counterparty.objects.in_bulk(ids)
    for counterparty_id, counterparty in counterparties.items():
        if region_at(history, counterparty_id, day, counterparty.region_id) != region.pk:
            continue
        dates, regions = history.get(counterparty_id, ([], []))
        since = None
        for valid_from, region_id in zip(dates, regions, strict=True):
            if valid_from > day:
                break
            if region_id == region.pk and since is None:
                since = valid_from
            elif region_id != region.pk:
                since = None
        found.append((counterparty, since))
    return sorted(found, key=lambda pair: pair[0].name.casefold())


def changes(region) -> list[Change]:
    """Every counterparty that came into ``region`` or left it, and when (the start of history aside), newest first."""
    from .models import HISTORY_START, Region

    regions = Region.objects.in_bulk()
    found = []
    history = region_history(set(CounterpartyRegion.objects.filter(region=region).values_list("counterparty_id",
                                                                                               flat=True)))  # fmt: skip
    from .models import Counterparty

    counterparties = Counterparty.objects.in_bulk(list(history))
    for counterparty_id, (dates, region_ids) in history.items():
        previous = None
        for valid_from, region_id in zip(dates, region_ids, strict=True):
            if valid_from > HISTORY_START and region_id != previous:
                if region_id == region.pk:
                    found.append(Change(valid_from, counterparties[counterparty_id], True, regions.get(previous)))
                elif previous == region.pk:
                    found.append(Change(valid_from, counterparties[counterparty_id], False, regions.get(region_id)))
            previous = region_id
    return sorted(found, key=lambda change: change.date, reverse=True)
