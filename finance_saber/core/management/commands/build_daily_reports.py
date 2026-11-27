import datetime

from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_date

from finance_saber.reporting import daily


class Command(BaseCommand):
    help = (
        "Work out the balance sheet and the P&L for the day (reporting/daily.py). Without arguments: what is due — "
        "today's once an hour, yesterday's after midnight; send_daily_reports does this every 5 minutes. With "
        "--from (and --to): every day of the range, e.g. to fill the history of the current month."
    )

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="start", type=parse_date, help="First day (YYYY-MM-DD).")
        parser.add_argument("--to", dest="end", type=parse_date, help="Last day (YYYY-MM-DD); default: --from.")

    def handle(self, start=None, end=None, **options):
        if start is None:
            days = daily.build_due()
        else:
            end = end or start
            if end < start:
                raise CommandError("--to is before --from.")
            days = [start + datetime.timedelta(days=step) for step in range((end - start).days + 1)]
            for day in days:
                daily.build(day)
        self.stdout.write(
            f"Daily balance sheet and P&L worked out: {', '.join(f'{day:%d.%m.%Y}' for day in days) or '—'}"
        )
