from pathlib import Path

from django.core.management.base import BaseCommand

from finance_saber.core import setup_transfer

DEFAULT = Path("seed") / "setup.json"


class Command(BaseCommand):
    help = (
        "Write the setup — report lines, categories, company codes and links, counterparties, cash desks, materials, "
        "services in recipes, landed-cost rules, «Дт-Кт» rows, service tariffs, compensations — to a JSON file that "
        "load_setup reads on another copy of the app (the server). Records are named, not numbered."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "path", type=Path, nargs="?", default=DEFAULT, help=f"Where to write it (default {DEFAULT})"
        )

    def handle(self, path, **options):
        package = setup_transfer.export()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(setup_transfer.dumps(package), encoding="utf-8")
        for name, rows in package["sections"].items():
            self.stdout.write(f"  {setup_transfer.SECTION_LABELS[name]}: {len(rows)}")
        self.stdout.write(self.style.SUCCESS(f"Setup written to {path}"))
