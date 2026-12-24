import datetime
from unittest import mock

from django.test import TestCase
from huey.contrib.djhuey import HUEY

from . import rtfp
from .models import Ingredient, PriceArea, PriceObservation, PriceSource
from .services import resolve_price
from .tasks import check_price_freshness

run_freshness_check = check_price_freshness.call_local.__wrapped__


class LatePriceFallbackTests(TestCase):
    """When a new month's prices haven't landed, the last known price is used."""

    def setUp(self):
        self.area = PriceArea.objects.create(name="Testville", state="Test")
        self.garri = Ingredient.objects.create(name="Test garri", unit="kg")

    def observe(self, price_naira, observed_on):
        return PriceObservation.objects.create(
            ingredient=self.garri,
            area=self.area,
            unit="kg",
            price_kobo=price_naira * 100,
            observed_on=observed_on,
        )

    def test_four_month_old_price_is_still_used_and_aged_for_inflation(self):
        self.observe(1000, datetime.date(2026, 6, 1))
        resolved = resolve_price(self.garri, self.area, as_of=datetime.date(2026, 10, 1))
        self.assertIsNotNone(resolved)
        self.assertTrue(resolved.was_projected)
        self.assertGreater(resolved.price_kobo, 1000 * 100)

    def test_newest_price_wins_once_it_arrives(self):
        self.observe(1000, datetime.date(2026, 6, 1))
        self.observe(1200, datetime.date(2026, 9, 1))
        resolved = resolve_price(self.garri, self.area, as_of=datetime.date(2026, 9, 15))
        self.assertEqual(resolved.price_kobo, 1200 * 100)

    def test_price_older_than_the_limit_is_dropped(self):
        self.observe(1000, datetime.date(2026, 1, 1))
        self.assertIsNone(resolve_price(self.garri, self.area, as_of=datetime.date(2026, 10, 1)))


@mock.patch("core.pricing.tasks.mail_tasks.send_email_to_address")
@mock.patch("core.pricing.tasks.timezone.localdate")
class PriceFreshnessAlertTests(TestCase):
    def setUp(self):
        # The once-a-week alert key outlives a test; drop it so each test starts unalerted.
        HUEY.get("price-freshness-alert.2026-W42")
        # The seed migration writes a catalogue with estimates dated the day it ran; start clean.
        Ingredient.objects.all().delete()
        self.area = PriceArea.objects.create(name="Alertville", state="Test")
        ingredient = Ingredient.objects.create(name="Test rice", unit="kg")
        self.observation = PriceObservation.objects.create(
            ingredient=ingredient, area=self.area, unit="kg", price_kobo=1, observed_on=datetime.date(2026, 6, 1)
        )

    def test_no_check_before_the_eleventh(self, today, send):
        today.return_value = datetime.date(2026, 10, 5)
        self.assertEqual(run_freshness_check(), {"checked": False})
        send.assert_not_called()

    def test_stale_prices_send_one_alert_per_week(self, today, send):
        today.return_value = datetime.date(2026, 10, 12)
        run_freshness_check()
        run_freshness_check()
        self.assertEqual(send.call_count, 1)
        self.assertIn("June 01, 2026", send.call_args.args[2])

    def test_fresh_prices_send_nothing(self, today, send):
        today.return_value = datetime.date(2026, 7, 15)
        result = run_freshness_check()
        self.assertFalse(result["stale"])
        send.assert_not_called()

    def test_one_fresh_staple_does_not_hide_a_stale_ingredient(self, today, send):
        fresh = Ingredient.objects.create(name="Test egg", unit="piece")
        PriceObservation.objects.create(
            ingredient=fresh, area=self.area, unit="piece", price_kobo=1, observed_on=datetime.date(2026, 10, 1)
        )
        today.return_value = datetime.date(2026, 10, 12)
        result = run_freshness_check()
        self.assertTrue(result["stale"])
        self.assertEqual(result["stale_ingredients"], 1)
        self.assertIn("Test rice", send.call_args.args[2])
        self.assertNotIn("Test egg", send.call_args.args[2])

    def test_an_ingredient_never_priced_counts_as_stale(self, today, send):
        self.observation.observed_on = datetime.date(2026, 10, 1)
        self.observation.save()
        Ingredient.objects.create(name="Test ugu", unit="bunch")
        today.return_value = datetime.date(2026, 10, 12)
        self.assertEqual(run_freshness_check()["stale_ingredients"], 1)
        self.assertIn("Test ugu", send.call_args.args[2])


RTFP_HEADER = "adm1_name,adm2_name,mkt_name,price_date,currency,c_rice,c_eggs,c_onions,c_fish\n"


def rtfp_csv(*rows):
    return RTFP_HEADER + "".join(",".join(str(v) for v in row) + "\n" for row in rows)


class RTFPImportTests(TestCase):
    """Runs against the seeded catalogue, so it also checks the mapping names exist."""

    as_of = datetime.date(2026, 12, 24)

    def setUp(self):
        # Production's seeded estimates date from when the migration ran in August;
        # the test database's are dated today, which would outrank any RTFP month.
        PriceObservation.objects.filter(source=PriceSource.ESTIMATE).update(observed_on=datetime.date(2026, 8, 27))

    def run_import(self, csv_text, **kwargs):
        release = rtfp.Release(version="2026-12-14", file_name="x.csv", csv_text=csv_text)
        return rtfp.import_release(release, as_of=self.as_of, **kwargs)

    def rtfp_price(self, area, ingredient, observed_on=datetime.date(2026, 12, 1)):
        return PriceObservation.objects.get(
            area__name=area, ingredient__name=ingredient, observed_on=observed_on, source=PriceSource.RTFP
        )

    def test_prices_are_converted_to_the_catalogue_unit(self):
        # Rice is quoted per 2.8 kg, eggs per 30 and onions per 0.5 kg.
        result = self.run_import(rtfp_csv(("Lagos", "Kosofe", "Lagos", "2026-12-01", "NGN", 2800, 3000, 500, 900)))
        self.assertEqual(result.skipped_missing, set())
        self.assertEqual(self.rtfp_price("Lagos", "Rice (imported)").price_kobo, 1000 * 100)
        self.assertEqual(self.rtfp_price("Lagos", "Egg").price_kobo, 100 * 100)
        onion = self.rtfp_price("Lagos", "Onion")
        self.assertEqual((onion.price_kobo, onion.unit), (1000 * 100, "kg"))
        # Fish is unmapped: the species is unknown.
        self.assertEqual(result.created, 3)

    def test_newest_rtfp_price_replaces_the_seeded_estimate_in_costing(self):
        self.run_import(rtfp_csv(("Lagos", "Kosofe", "Lagos", "2026-12-01", "NGN", 2800, "", "", "")))
        rice = Ingredient.objects.get(name="Rice (imported)")
        resolved = resolve_price(rice, PriceArea.objects.get(name="Lagos"), as_of=self.as_of)
        self.assertEqual((resolved.source, resolved.price_kobo), (PriceSource.RTFP, 1000 * 100))

    def test_zone_average_prices_cities_without_a_market(self):
        self.run_import(rtfp_csv(("Geopolitical Zone", "South South", "South South", "2026-12-01", "NGN", 2800, "", "", "")))
        for city in ("Port Harcourt", "Benin City"):
            self.assertIn("South South zone average", self.rtfp_price(city, "Rice (imported)").note)

    def test_a_revised_release_updates_the_month_instead_of_duplicating_it(self):
        row = ("Lagos", "Kosofe", "Lagos", "2026-12-01", "NGN", 2800, "", "", "")
        self.run_import(rtfp_csv(row))
        result = self.run_import(rtfp_csv(row[:5] + (5600,) + row[6:]))
        self.assertEqual((result.created, result.updated), (0, 1))
        self.assertEqual(self.rtfp_price("Lagos", "Rice (imported)").price_kobo, 2000 * 100)
        self.assertEqual(self.run_import(rtfp_csv(row[:5] + (5600,) + row[6:])).unchanged, 1)

    def test_only_recent_months_up_to_today_are_imported(self):
        result = self.run_import(
            rtfp_csv(
                ("Lagos", "Kosofe", "Lagos", "2026-06-01", "NGN", 2800, "", "", ""),  # 7th month back
                ("Lagos", "Kosofe", "Lagos", "2026-07-01", "NGN", 2800, "", "", ""),  # 6th month back
                ("Lagos", "Kosofe", "Lagos", "2027-01-01", "NGN", 2800, "", "", ""),  # future
                ("Borno", "Biu", "Biu", "2026-12-01", "NGN", 2800, "", "", ""),  # not an app city
            )
        )
        self.assertEqual(result.created, 1)
        self.rtfp_price("Lagos", "Rice (imported)", datetime.date(2026, 7, 1))

    def test_dry_run_writes_nothing(self):
        result = self.run_import(
            rtfp_csv(("Lagos", "Kosofe", "Lagos", "2026-12-01", "NGN", 2800, 3000, "", "")), dry_run=True
        )
        self.assertEqual(len(result.prices), 2)
        self.assertFalse(PriceObservation.objects.filter(source=PriceSource.RTFP).exists())

    def test_download_link_is_found_for_the_current_release(self):
        page = (
            '<a class="download" href="https://microdata.worldbank.org/catalog/4503/download/1" '
            'title="NGA_RTP_ticker_info_mkt_2007_2026-12-14.zip">x</a>'
            '<a class="download" href="https://microdata.worldbank.org/catalog/4503/download/2" '
            'title="NGA_RTFP_mkt_2007_2026-11-17.zip">x</a>'
            '<a class="download" href="https://microdata.worldbank.org/catalog/4503/download/3" '
            'title="NGA_RTFP_mkt_2007_2026-12-14.zip">x</a>'
        )
        self.assertTrue(rtfp.find_download_url(page, "NGA_RTFP_mkt_2007_2026-12-14.csv").endswith("/download/3"))
        with self.assertRaises(rtfp.RTFPError):
            rtfp.find_download_url(page, "NGA_RTFP_mkt_2007_2027-01-10.csv")
