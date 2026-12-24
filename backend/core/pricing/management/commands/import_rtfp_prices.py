from pathlib import Path

from django.core.management.base import BaseCommand

from core.pricing import rtfp


class Command(BaseCommand):
    help = (
        "Import Nigerian food prices from the World Bank RTFP feed. The same import "
        "runs weekly on the Huey schedule; use this to run it now or to preview it."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Show the prices that would be written, write nothing."
        )
        parser.add_argument(
            "--months", type=int, default=rtfp.MONTHS_TO_IMPORT, help="How many recent months to import."
        )
        parser.add_argument(
            "--file", help="Import a downloaded NGA_RTFP_mkt_*.csv instead of fetching the latest release."
        )

    def handle(self, *args, dry_run=False, months=rtfp.MONTHS_TO_IMPORT, file=None, **options):
        if file:
            path = Path(file)
            release = rtfp.Release(
                version=path.stem.rsplit("_", 1)[-1],
                file_name=path.name,
                csv_text=path.read_text(encoding="utf-8-sig"),
            )
        else:
            self.stdout.write("Fetching the latest RTFP release from the World Bank...")
            release = rtfp.fetch_latest_release()

        result = rtfp.import_release(release, months=months, dry_run=dry_run)

        if dry_run:
            latest = {}
            for area, ingredient, observed_on, kobo in result.prices:
                key = (area, ingredient)
                if key not in latest or observed_on > latest[key][0]:
                    latest[key] = (observed_on, kobo)
            self.stdout.write(f"Release {release.version}, newest month per area (nothing written):")
            for (area, ingredient), (observed_on, kobo) in sorted(latest.items()):
                self.stdout.write(f"  {area:<14} {ingredient:<16} {observed_on}  NGN {kobo / 100:,.0f}")
            self.stdout.write(f"{len(result.prices)} prices would be written.")
        else:
            self.stdout.write(self.style.SUCCESS(f"Imported RTFP {release.version}: {result.as_dict()}"))
