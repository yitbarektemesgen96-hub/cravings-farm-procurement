
import re
import sqlite3
import threading
import logging
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from apscheduler.schedulers.background import BackgroundScheduler
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError


# ==================================================
# CONFIGURATION
# ==================================================

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
DATABASE = BASE_DIR / "cravings_prices.db"

FRESH_CORNER_URL = (
    "https://zemengebeya.et/storeDetail"
    "?storeId=ckLY000001Oboy8SO7G4"
)

TIMEZONE = ZoneInfo("Africa/Addis_Ababa")
MAX_PAGES = 100

CORRUPTED_RATING_SUFFIX = re.compile(
    r"\s*\(\s*\d+\s+Ratings?\s*\)\s*$",
    re.IGNORECASE
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)

logger = logging.getLogger("CravingsBackend")

app = FastAPI(
    title="Cravings Farm Procurement API",
    version="1.4.0"
)

scheduler = BackgroundScheduler(timezone=TIMEZONE)
scrape_lock = threading.Lock()


# ==================================================
# DATABASE
# ==================================================

def get_connection():
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database():
    with get_connection() as connection:

        connection.execute("""
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_name TEXT NOT NULL,
                price REAL NOT NULL,
                currency TEXT DEFAULT 'ETB',
                recorded_at TEXT NOT NULL,
                availability TEXT DEFAULT 'Available'
            )
        """)

        columns = [
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(price_history)"
            ).fetchall()
        ]

        if "availability" not in columns:
            connection.execute("""
                ALTER TABLE price_history
                ADD COLUMN availability TEXT DEFAULT 'Available'
            """)

        connection.commit()


# ==================================================
# DATA VALIDATION
# ==================================================

def is_corrupted_product_name(product_name):

    if not product_name:
        return True

    return bool(
        CORRUPTED_RATING_SUFFIX.search(
            product_name.strip()
        )
    )


def normalize_product_name(product_name):
    return product_name.strip().casefold()


# ==================================================
# PRICE AND PRODUCT EXTRACTION
# ==================================================

def parse_price(price_text):

    if not price_text:
        return None

    match = re.search(
        r"([\d,]+(?:\.\d+)?)\s*ETB",
        price_text,
        re.IGNORECASE
    )

    if not match:
        return None

    try:
        price = float(
            match.group(1).replace(",", "")
        )

        return price if price > 0 else None

    except ValueError:
        return None


def extract_card_data(card):

    name = ""
    price = None
    card_text = ""

    try:
        card_text = card.inner_text(timeout=5000)
    except Exception:
        pass

    try:
        name = card.locator(
            ".offer-name"
        ).first.inner_text(timeout=3000).strip()

    except Exception:
        pass

    if not name:

        for selector in [
            ".product-name",
            ".offer-title",
            "p",
            "h3",
            "h4"
        ]:

            try:
                candidate = card.locator(
                    selector
                ).first.inner_text(timeout=2000).strip()

                if candidate and not re.search(
                    r"^\d+(?:\.\d+)?$",
                    candidate
                ):
                    name = candidate
                    break

            except Exception:
                continue

    try:
        price_text = card.locator(
            ".offer-price .amount"
        ).first.inner_text(timeout=3000).strip()

        price = parse_price(price_text)

    except Exception:
        pass

    if price is None:
        price = parse_price(card_text)

    if not name or price is None:
        return None

    availability = (
        "Sold Out"
        if "sold out" in card_text.lower()
        else "Available"
    )

    return {
        "product_name": name,
        "price": price,
        "currency": "ETB",
        "availability": availability
    }


def extract_products(page):

    products = {}

    cards = page.locator(".offer-item")
    card_count = cards.count()

    for index in range(card_count):

        try:
            product = extract_card_data(
                cards.nth(index)
            )

            if not product:

                logger.warning(
                    "Page card %s could not be extracted.",
                    index + 1
                )

                continue

            key = normalize_product_name(
                product["product_name"]
            )

            # Keep one current entry per normalized name.
            products[key] = product

        except Exception:

            logger.exception(
                "Error extracting product card %s.",
                index + 1
            )

    return products


# ==================================================
# PAGINATION
# ==================================================

def get_current_page_number(page):

    selectors = [
        ".el-pager li.is-active",
        ".el-pager li[aria-current='true']",
        ".el-pagination li[aria-current='true']"
    ]

    for selector in selectors:

        try:
            element = page.locator(selector).first

            if element.count():

                label = (
                    element.get_attribute("aria-label") or ""
                )

                text_value = element.inner_text().strip()

                match = re.search(
                    r"page\s+(\d+)",
                    label,
                    re.IGNORECASE
                )

                if match:
                    return int(match.group(1))

                if text_value.isdigit():
                    return int(text_value)

        except Exception:
            continue

    return None


def get_page_signature(page):

    try:
        return tuple(
            item.strip()
            for item in page.locator(
                ".offer-item"
            ).all_inner_texts()
        )

    except Exception:
        return ()


def is_next_button_disabled(button):

    try:

        if not button.count():
            return True

        if not button.is_visible():
            return True

        classes = (
            button.get_attribute("class") or ""
        ).lower()

        if "disabled" in classes:
            return True

        if button.get_attribute("disabled") is not None:
            return True

        if button.get_attribute("aria-disabled") == "true":
            return True

        return False

    except Exception:
        return True


def click_next_page(page):

    """
    Navigate using the actual active page number.

    Product signatures are deliberately NOT used to decide
    whether pagination has finished. Two different pages can
    contain identical product cards.
    """

    button = page.locator(
        ".el-pagination .btn-next"
    ).first

    try:

        if is_next_button_disabled(button):
            logger.info("Next button is disabled. Last page reached.")
            return False

        old_page = get_current_page_number(page)

        if old_page is None:

            logger.warning(
                "Could not identify the current page number."
            )

            return False

        button.click(timeout=10000)

        page.wait_for_function(
            """oldPage => {

                const active = document.querySelector(
                    '.el-pager li.is-active'
                );

                if (!active) {
                    return false;
                }

                const newPage = parseInt(
                    active.innerText.trim()
                );

                return Number.isFinite(newPage)
                    && newPage > oldPage;
            }""",
            arg=old_page,
            timeout=20000
        )

        page.wait_for_selector(
            ".offer-item",
            timeout=15000
        )

        # Allow the product cards to finish rendering.
        page.wait_for_timeout(1200)

        new_page = get_current_page_number(page)

        if new_page is None or new_page <= old_page:

            logger.warning(
                "Page number did not advance correctly: %s -> %s.",
                old_page,
                new_page
            )

            return False

        logger.info(
            "Pagination confirmed: page %s -> page %s.",
            old_page,
            new_page
        )

        return True

    except PlaywrightTimeoutError:

        logger.warning(
            "Timed out waiting for the next page."
        )

        return False

    except Exception:

        logger.exception(
            "Pagination error."
        )

        return False


# ==================================================
# FRESH CORNER SCRAPER
# ==================================================

def scrape_fresh_corner():

    all_products = {}
    visited_page_numbers = set()
    visited_signatures = {}

    visited_pages = 0

    with sync_playwright() as playwright:

        browser = playwright.chromium.launch(
            headless=True
        )

        page = browser.new_page(
            viewport={
                "width": 1440,
                "height": 1000
            }
        )

        try:

            logger.info(
                "Opening Fresh Corner store..."
            )

            page.goto(
                FRESH_CORNER_URL,
                wait_until="domcontentloaded",
                timeout=90000
            )

            page.wait_for_selector(
                ".offer-item",
                timeout=60000
            )

            page.wait_for_timeout(2500)

            for iteration in range(1, MAX_PAGES + 1):

                actual_page = get_current_page_number(page)

                if actual_page is None:

                    logger.error(
                        "Could not read the active page number. "
                        "Stopping to avoid incomplete collection."
                    )

                    break

                if actual_page in visited_page_numbers:

                    logger.error(
                        "Page %s was reached twice. "
                        "Stopping to prevent an infinite loop.",
                        actual_page
                    )

                    break

                visited_page_numbers.add(actual_page)
                visited_pages += 1

                cards = page.locator(".offer-item")
                card_count = cards.count()

                if card_count == 0:

                    logger.error(
                        "No product cards found on page %s.",
                        actual_page
                    )

                    break

                signature = get_page_signature(page)

                if signature in visited_signatures:

                    previous_page = visited_signatures[signature]

                    logger.warning(
                        "Page %s has the same product-card content "
                        "as page %s. Continuing pagination.",
                        actual_page,
                        previous_page
                    )

                else:

                    visited_signatures[signature] = actual_page

                page_products = extract_products(page)

                new_products = 0
                updated_products = 0

                for key, product in page_products.items():

                    if key not in all_products:
                        new_products += 1

                    else:
                        updated_products += 1

                    all_products[key] = product

                logger.info(
                    "Page %s: %s cards, %s extracted, "
                    "%s new, %s repeated names, "
                    "%s unique products total.",
                    actual_page,
                    card_count,
                    len(page_products),
                    new_products,
                    updated_products,
                    len(all_products)
                )

                if len(page_products) < card_count:

                    logger.warning(
                        "Page %s: %s cards were not extracted.",
                        actual_page,
                        card_count - len(page_products)
                    )

                # Stop only when the actual Next button is disabled
                # or navigation cannot be confirmed.
                if is_next_button_disabled(
                    page.locator(".el-pagination .btn-next").first
                ):

                    logger.info(
                        "Last page reached: page %s.",
                        actual_page
                    )

                    break

                if not click_next_page(page):

                    logger.error(
                        "Could not advance after page %s. "
                        "Collection may be incomplete.",
                        actual_page
                    )

                    break

            else:

                logger.warning(
                    "Maximum page safety limit reached."
                )

            logger.info(
                "SCRAPING COMPLETE: Visited %s pages; "
                "collected %s unique products.",
                visited_pages,
                len(all_products)
            )

            logger.info(
                "Repeated page signatures detected: %s.",
                max(
                    0,
                    visited_pages - len(visited_signatures)
                )
            )

        finally:

            browser.close()

    return list(all_products.values())


# ==================================================
# SAVE PRICE HISTORY
# ==================================================

def save_prices(products):

    if not products:
        return

    recorded_at = datetime.now(
        TIMEZONE
    ).isoformat()

    with get_connection() as connection:

        for product in products:

            connection.execute("""
                INSERT INTO price_history (
                    product_name,
                    price,
                    currency,
                    recorded_at,
                    availability
                )
                VALUES (?, ?, ?, ?, ?)
            """, (
                product["product_name"],
                product["price"],
                product["currency"],
                recorded_at,
                product["availability"]
            ))

        connection.commit()


# ==================================================
# SCRAPING JOB
# ==================================================

def check_prices():

    if not scrape_lock.acquire(blocking=False):

        logger.warning(
            "A scraping operation is already running."
        )

        return

    try:

        logger.info(
            "Starting Fresh Corner price collection..."
        )

        products = scrape_fresh_corner()

        if not products:

            logger.warning(
                "No products collected. Database unchanged."
            )

            return

        save_prices(products)

        logger.info(
            "Successfully saved %s Fresh Corner products.",
            len(products)
        )

    except Exception:

        logger.exception(
            "Fresh Corner collection failed."
        )

    finally:

        scrape_lock.release()


# ==================================================
# STARTUP AND SCHEDULER
# ==================================================

@app.on_event("startup")
def startup():

    initialize_database()

    threading.Thread(
        target=check_prices,
        daemon=True
    ).start()

    scheduler.add_job(
        check_prices,
        trigger="interval",
        hours=6,
        id="fresh_corner_monitor",
        max_instances=1,
        coalesce=True,
        replace_existing=True
    )

    scheduler.start()

    logger.info(
        "Cravings backend started."
    )

    logger.info(
        "Fresh Corner monitoring interval: 6 hours."
    )


@app.on_event("shutdown")
def shutdown():

    if scheduler.running:
        scheduler.shutdown(wait=False)


# ==================================================
# WEBSITE
# ==================================================

@app.get("/")
def homepage():

    index_file = PROJECT_DIR / "index.html"

    if not index_file.exists():

        raise HTTPException(
            status_code=404,
            detail="index.html was not found."
        )

    return FileResponse(index_file)


assets_folder = PROJECT_DIR / "assets"

if assets_folder.exists():

    app.mount(
        "/assets",
        StaticFiles(directory=assets_folder),
        name="assets"
    )


# ==================================================
# API: PROCUREMENT PRICES
# ==================================================

@app.get("/api/procurement-prices")
def procurement_prices():

    with get_connection() as connection:

        rows = connection.execute("""
            SELECT
                id,
                product_name,
                price,
                currency,
                recorded_at,
                availability
            FROM price_history
            ORDER BY id DESC
        """).fetchall()

    latest_products = {}

    for row in rows:

        product_name = row["product_name"]

        if is_corrupted_product_name(product_name):
            continue

        key = normalize_product_name(product_name)

        if key in latest_products:
            continue

        latest_products[key] = {
            "product_name": product_name,
            "price": row["price"],
            "currency": row["currency"] or "ETB",
            "price_unit": "unverified",
            "availability": row["availability"] or "Available",
            "recorded_at": row["recorded_at"],
            "source": "Fresh Corner",
            "note": (
                "Confirm the selling unit before "
                "comparing with ETB/kg."
            )
        }

    products = sorted(
        latest_products.values(),
        key=lambda item: item["product_name"].casefold()
    )

    latest_update = max(
        (
            item["recorded_at"]
            for item in products
        ),
        default=None
    )

    return {
        "source": "Fresh Corner",
        "count": len(products),
        "latest_update": latest_update,
        "warning": (
            "Fresh Corner prices are raw market prices. "
            "Confirm product units before comparing."
        ),
        "products": products
    }


# ==================================================
# API: PRICE TREND
# ==================================================

@app.get("/api/trend")
def price_trend(product: str = None):

    with get_connection() as connection:

        rows = connection.execute("""
            SELECT
                id,
                product_name,
                price,
                currency,
                recorded_at,
                availability
            FROM price_history
            ORDER BY recorded_at ASC, id ASC
        """).fetchall()

    history = []

    for row in rows:

        if is_corrupted_product_name(row["product_name"]):
            continue

        if product and (
            normalize_product_name(row["product_name"])
            != normalize_product_name(product)
        ):
            continue

        history.append({
            "product_name": row["product_name"],
            "price": row["price"],
            "currency": row["currency"],
            "recorded_at": row["recorded_at"],
            "availability": row["availability"]
        })

    return {
        "count": len(history),
        "history": history
    }


# ==================================================
# API: MANUAL REFRESH
# ==================================================

@app.post("/api/refresh")
def manual_refresh():

    if not scrape_lock.acquire(blocking=False):

        return {
            "status": "already_running",
            "message": (
                "Fresh Corner collection is already running."
            )
        }

    scrape_lock.release()

    threading.Thread(
        target=check_prices,
        daemon=True
    ).start()

    return {
        "status": "started",
        "message": (
            "Fresh Corner price collection started."
        )
    }


# ==================================================
# API: SYSTEM STATUS
# ==================================================

@app.get("/api/status")
def system_status():

    with get_connection() as connection:

        count = connection.execute("""
            SELECT COUNT(*) AS total
            FROM price_history
        """).fetchone()["total"]

        rows = connection.execute("""
            SELECT DISTINCT product_name
            FROM price_history
        """).fetchall()

    valid_names = {
        normalize_product_name(row["product_name"])
        for row in rows
        if not is_corrupted_product_name(
            row["product_name"]
        )
    }

    return {
        "status": "online",
        "database": "connected",
        "total_price_records": count,
        "unique_products": len(valid_names),
        "monitoring_interval": "6 hours",
        "timezone": "Africa/Addis_Ababa",
        "source": "Fresh Corner"
    }
