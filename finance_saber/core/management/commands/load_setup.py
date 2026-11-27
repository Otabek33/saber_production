from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from finance_saber.core import setup_transfer


class Command(BaseCommand):
    help = (
        "Load a setup file written by export_setup: each record is found by its name (INN, code) and created or "
        "updated; nothing is deleted, live data is kept. Safe to run again. Try it first with --dry-run."
    )

    def add_arguments(self, parser):
        parser.add_argument("path", type=Path, help="The setup .json file, e.g. seed/setup.json")
        parser.add_argument("--dry-run", action="store_true", help="Show what would change, save nothing")

    def handle(self, path, dry_run, **options):
        if not path.is_file():
            raise CommandError(f"File not found: {path}")
        try:
            package = setup_transfer.read(path.read_bytes())
        except setup_transfer.SetupError as error:
            raise CommandError(str(error)) from error
        report = setup_transfer.load(package, dry_run=dry_run)
        for label, tally in report.rows():
            self.stdout.write(f"  {label}: {tally.created} new, {tally.updated} changed, {tally.unchanged} unchanged")
        for section, name, what in report.problems:
            self.stdout.write(self.style.WARNING(f"  skipped · {section} · {name}: {what}"))
        if dry_run:
            self.stdout.write(self.style.WARNING("Dry run: nothing was saved."))
        else:
            self.stdout.write(self.style.SUCCESS("Setup loaded."))
