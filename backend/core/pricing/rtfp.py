"""Import monthly food prices from the World Bank Real-Time Food Prices (RTFP) feed.

The feed publishes, for each Nigerian market and commodity, a modelled monthly
price. Its `c_<commodity>` ("close") column equals the surveyed price in months
where a survey reading exists and is the model's estimate otherwise, so it is
filled for every month. Most of the markets surveyed are in the north-east; for
the cities this app prices, nearly every month is an estimate, which is why these
observations are stored with source=RTFP and never as a survey.

Data: Andrée, B. P. J. (2021). Monthly food price estimates by product and market,
NGA_2021_RTFP_v02_M, World Bank Microdata Library. https://doi.org/10.48529/2ZH0-JF55
Published as open data; attribution required, and the World Bank must not be
presented as endorsing the app.
"""

import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import requests
from django.db import transaction
from django.utils import timezone
from loguru import logger

from .models import Ingredient, PriceArea, PriceObservation, PriceSource

CATALOG_URL = "https://microdata.worldbank.org"
STUDY_ID = 4503
STUDY_IDNO = "NGA_2021_RTFP_v02_M"
REQUEST_TIMEOUT = 60
USER_AGENT = "Mozilla/5.0 (compatible; food-price-importer)"

# Older months are re-imported on every run because each release revises recent
# estimates. Costing ignores anything older than MAX_PRICE_AGE_DAYS anyway.
MONTHS_TO_IMPORT = 6

# RTFP ticker -> (catalogue ingredient, how many of that ingredient's pricing units
# the RTFP price is quoted for). RTFP quotes rice per 2.8 kg and eggs per 30, for
# example, so the price per kg or per egg is the RTFP price divided by that number.
#
# Left out on purpose: fish (species unknown), gari (catalogue prices it per derica),
# yam (per piece; RTFP per 2.5 kg), milk (400 g tin vs sachet), and maize flour,
# millet, sorghum and rice_fao (not in the catalogue, or a duplicate series).
COMMODITIES = {
    "rice": ("Rice (imported)", Decimal("2.8")),
    "beans": ("Beans (brown)", Decimal("2.5")),
    "eggs": ("Egg", Decimal("30")),
    "groundnuts": ("Groundnut", Decimal("2.2")),
    "maize_fao": ("Maize", Decimal("1")),
    "meat_beef": ("Beef", Decimal("1")),
    "meat_goat": ("Goat meat", Decimal("1")),
    "onions": ("Onion", Decimal("0.5")),
}

# (adm1_name, mkt_name) in the RTFP file -> PriceArea name. Port Harcourt, Benin
# City and Enugu have no market of their own, so they take their geopolitical
# zone's average, which is closer to them than another city's price.
MARKETS = {
    ("Lagos", "Lagos"): ["Lagos"],
    ("Oyo", "Ibadan"): ["Ibadan"],
    # Listed under adm1 "National Average", but it is the Abuja market (its
    # coordinates are Abuja's, and its prices differ from the North Central zone).
    ("National Average", "Abuja"): ["Abuja"],
    ("Kano State (1)", "Kano"): ["Kano"],
    ("Abia", "Aba"): ["Aba"],
    ("Geopolitical Zone", "South South"): ["Port Harcourt", "Benin City"],
    ("Geopolitical Zone", "South East"): ["Enugu"],
}


class RTFPError(Exception):
    """The release could not be found, downloaded or read."""


@dataclass
class Release:
    version: str
    file_name: str
    csv_text: str


@dataclass
class ImportResult:
    version: str
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped_missing: set = field(default_factory=set)
    prices: list = field(default_factory=list)

    def as_dict(self):
        return {
            "version": self.version,
            "created": self.created,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "skipped_missing": sorted(self.skipped_missing),
        }


def _session():
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    return session


def latest_release_file_name(session):
    """The current release's CSV name, e.g. NGA_RTFP_mkt_2007_2026-12-14.csv."""
    url = f"{CATALOG_URL}/index.php/api/catalog/{STUDY_IDNO}/data_files"
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    files = response.json().get("datafiles") or {}
    for entry in files.values():
        name = entry.get("file_name") or ""
        if name.startswith("NGA_RTFP_mkt_") and name.endswith(".csv"):
            return name
    raise RTFPError(f"No market price file listed at {url}")


def find_download_url(page_html, file_name):
    """The download link for `file_name` on the get-microdata page, which serves it zipped."""
    zip_name = re.escape(file_name[: -len(".csv")] + ".zip")
    pattern = (
        r'href="(https://microdata\.worldbank\.org/catalog/' + str(STUDY_ID) + r'/download/\d+)"'
        r'[^>]*title="' + zip_name + '"'
    )
    match = re.search(pattern, page_html)
    if not match:
        raise RTFPError(f"No download link for {file_name}; the World Bank page may have changed")
    return match.group(1)


def fetch_latest_release():
    """Download the newest RTFP release for Nigeria.

    The files sit behind a one-click open-data terms form; submitting it is what a
    browser does before the download links appear.
    """
    session = _session()
    file_name = latest_release_file_name(session)

    page_url = f"{CATALOG_URL}/catalog/{STUDY_ID}/get-microdata"
    page = session.get(page_url, timeout=REQUEST_TIMEOUT)
    page.raise_for_status()
    token = re.search(r'name="ncsrf" value="([^"]+)"', page.text)
    if token:
        page = session.post(
            page_url, data={"ncsrf": token.group(1), "accept": "Accept"}, timeout=REQUEST_TIMEOUT
        )
        page.raise_for_status()

    download = session.get(find_download_url(page.text, file_name), timeout=REQUEST_TIMEOUT)
    download.raise_for_status()
    try:
        with zipfile.ZipFile(io.BytesIO(download.content)) as archive:
            csv_text = archive.read(file_name).decode("utf-8-sig")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise RTFPError(f"Could not read {file_name} from the download: {exc}") from exc

    version = re.search(r"(\d{4}-\d{2}-\d{2})\.csv$", file_name)
    return Release(version=version.group(1) if version else file_name, file_name=file_name, csv_text=csv_text)


def _first_month_to_import(as_of, months):
    month_index = as_of.year * 12 + (as_of.month - 1) - (months - 1)
    return date(month_index // 12, month_index % 12 + 1, 1)


def parse_prices(csv_text, as_of, months=MONTHS_TO_IMPORT):
    """Yield (area_name, ingredient_name, observed_on, price_kobo, market_label) rows."""
    since = _first_month_to_import(as_of, months)
    for row in csv.DictReader(io.StringIO(csv_text)):
        area_names = MARKETS.get((row.get("adm1_name"), row.get("mkt_name")))
        if not area_names:
            continue
        if row.get("currency") != "NGN":
            continue
        try:
            observed_on = date.fromisoformat(row["price_date"])
        except (KeyError, ValueError):
            continue
        # The newest month is a nowcast for the current month: keep it, but never
        # store a date that is still in the future.
        if observed_on < since or observed_on > as_of:
            continue

        market_label = row["mkt_name"]
        if row["adm1_name"] == "Geopolitical Zone":
            market_label = f"{market_label} zone average"

        for ticker, (ingredient_name, quantity) in COMMODITIES.items():
            raw = (row.get(f"c_{ticker}") or "").strip()
            if not raw:
                continue
            try:
                price = Decimal(raw)
            except ArithmeticError:
                continue
            if price <= 0:
                continue
            price_kobo = int((price / quantity * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
            for area_name in area_names:
                yield area_name, ingredient_name, observed_on, price_kobo, market_label


def import_release(release, as_of=None, months=MONTHS_TO_IMPORT, dry_run=False):
    """Write the release's prices as RTFP observations, one per ingredient, area and month.

    Each release revises recent months, so a month already imported is updated in
    place rather than duplicated: there is one RTFP figure per month, the latest.
    """
    as_of = as_of or timezone.localdate()
    result = ImportResult(version=release.version)

    areas = {a.name: a for a in PriceArea.objects.filter(is_active=True)}
    ingredients = {
        i.name: i
        for i in Ingredient.objects.filter(is_active=True, name__in=[c[0] for c in COMMODITIES.values()])
    }

    with transaction.atomic():
        for area_name, ingredient_name, observed_on, price_kobo, market in parse_prices(
            release.csv_text, as_of, months
        ):
            area = areas.get(area_name)
            ingredient = ingredients.get(ingredient_name)
            if area is None or ingredient is None:
                result.skipped_missing.add(area_name if area is None else ingredient_name)
                continue

            result.prices.append((area_name, ingredient_name, observed_on, price_kobo))
            if dry_run:
                continue

            note = f"World Bank RTFP {release.version}, {market} (modelled monthly estimate)"
            existing = PriceObservation.objects.filter(
                ingredient=ingredient, area=area, observed_on=observed_on, source=PriceSource.RTFP
            ).first()
            if existing is None:
                PriceObservation.objects.create(
                    ingredient=ingredient,
                    area=area,
                    unit=ingredient.unit,
                    price_kobo=price_kobo,
                    observed_on=observed_on,
                    source=PriceSource.RTFP,
                    note=note,
                )
                result.created += 1
            elif existing.price_kobo != price_kobo or existing.unit != ingredient.unit:
                existing.price_kobo = price_kobo
                existing.unit = ingredient.unit
                existing.note = note
                existing.save(update_fields=["price_kobo", "unit", "note", "date_last_modified"])
                result.updated += 1
            else:
                result.unchanged += 1

    if result.skipped_missing:
        logger.warning(f"[RTFP] Not in the catalogue or inactive, skipped: {sorted(result.skipped_missing)}")
    return result
