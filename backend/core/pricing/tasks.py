from django.conf import settings
from django.db.models import Max
from django.utils import timezone
from huey import crontab
from huey.contrib.djhuey import HUEY, db_periodic_task
from loguru import logger

from core.utils.tasks import mail as mail_tasks
from core.utils.tasks.schedule import once_per_slot

from . import rtfp
from .models import Ingredient, PriceObservation
from .services import MAX_PRICE_AGE_DAYS

# NBS data for month M usually lands within two months, so by the 11th the newest
# price should be no older than this. Anything older means a release is late or
# wasn't imported, and needs a person to look.
STALE_PRICE_ALERT_DAYS = 60

# New prices are expected by the 11th of each month.
PRICE_UPDATE_DUE_DAY = 11

# How many stale ingredients the alert names before summarising the rest.
ALERT_NAMES_SHOWN = 15


@db_periodic_task(crontab(day_of_week="1", hour="5", minute="30"), retries=2, retry_delay=3600)
@once_per_slot
def import_rtfp_prices():
    """Pull the newest World Bank RTFP release into price observations, weekly.

    The World Bank publishes a new release about every two weeks, and each one
    revises recent months, so a weekly run keeps prices within days of each release.
    Re-running is harmless: a month already imported is updated, not duplicated.
    A failed download is retried twice, an hour apart; after that, the freshness
    check below is what notices prices going stale.
    """
    release = rtfp.fetch_latest_release()
    result = rtfp.import_release(release)
    logger.info(f"[TASK] RTFP {release.version} imported: {result.as_dict()}")
    return result.as_dict()


@db_periodic_task(crontab(hour="9", minute="0"))
@once_per_slot
def check_price_freshness():
    """Email an alert, at most weekly, while any ingredient's price is overdue for an update.

    Checked per ingredient, not on the newest price overall: the RTFP import keeps
    a handful of staples fresh every month, which would otherwise hide every other
    ingredient quietly ageing out of meal-plan costs.

    Late data is not an emergency: the costing keeps using the last known price,
    adjusted for inflation, for up to MAX_PRICE_AGE_DAYS. This makes sure someone
    hears about it long before prices start dropping out of meal-plan costs.
    Runs daily so a missed run is caught up the next day.
    """
    today = timezone.localdate()
    if today.day < PRICE_UPDATE_DUE_DAY:
        return {"checked": False}

    names = list(Ingredient.objects.filter(is_active=True).values_list("name", flat=True))
    newest_by_name = dict(
        PriceObservation.objects.filter(ingredient__is_active=True)
        .values("ingredient__name")
        .annotate(newest=Max("observed_on"))
        .values_list("ingredient__name", "newest")
    )
    stale = sorted(
        (name for name in names
         if newest_by_name.get(name) is None
         or (today - newest_by_name[name]).days > STALE_PRICE_ALERT_DAYS),
        key=lambda name: (newest_by_name.get(name) is not None, newest_by_name.get(name), name),
    )
    if not stale:
        return {"checked": True, "stale": False, "stale_ingredients": 0}

    # One email per ISO week while the prices stay stale.
    week = today.strftime("%G-W%V")
    if not HUEY.put_if_empty(f"price-freshness-alert.{week}", "1", 8 * 24 * 3600):
        return {"checked": True, "stale": True, "stale_ingredients": len(stale), "alerted": False}

    if not newest_by_name:
        detail = "There are no prices in the database at all, so meal plans are not being costed."
    else:
        dated = [newest_by_name[name] for name in stale if newest_by_name.get(name)]
        oldest = min(dated) if dated else None
        detail = (
            f"{len(stale)} of {len(names)} ingredients have no price newer than "
            f"{STALE_PRICE_ALERT_DAYS} days."
        )
        if oldest is not None:
            age_days = (today - oldest).days
            days_left = MAX_PRICE_AGE_DAYS - age_days
            if days_left > 0:
                detail += (
                    f" The oldest is from {oldest:%B %d, %Y} ({age_days} days old). They are still "
                    f"being costed, adjusted for inflation, but in {days_left} days the oldest will be "
                    f"too old to use and will drop out of meal-plan costs."
                )
            else:
                detail += (
                    f" The oldest is from {oldest:%B %d, %Y} ({age_days} days old), past the "
                    f"{MAX_PRICE_AGE_DAYS}-day limit, so some ingredients are no longer being costed."
                )
        shown = ", ".join(stale[:ALERT_NAMES_SHOWN])
        more = len(stale) - ALERT_NAMES_SHOWN
        detail += f"</p><p>Overdue: {shown}{f', and {more} more' if more > 0 else ''}."

    message = (
        "<h3>Food prices are overdue for an update</h3>"
        f"<p>{detail}</p>"
        "<p>The World Bank RTFP import refreshes a few staples every week. For the rest, "
        "import the latest NBS Selected Food Price Watch, or add prices under "
        "Pricing → Price Observations in the admin.</p>"
    )
    recipient = settings.PRICE_ALERT_EMAIL
    mail_tasks.send_email_to_address(
        recipient, "[NutriLens] Food prices are overdue for an update", message, "NutriLens Team"
    )
    logger.warning(f"[TASK] {len(stale)} ingredient prices are stale; alert sent to {recipient}")
    return {"checked": True, "stale": True, "stale_ingredients": len(stale), "alerted": True}
