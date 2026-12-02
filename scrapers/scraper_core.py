"""
scraper_core.py
---------------
Shared scraping engine for all four skroutz.gr category scrapers.

scrapers/{phones,laptops,tablets,smartwatches}.py are thin entry points that
call scrape(CONFIGS["<category>"]) — the pagination loop, card parsing, retry
logic, markup-drift guard, and CSV writing all live here.

Output: date-stamped raw CSV in the category folder (see CONFIGS).

Dependencies: undetected-chromedriver, selenium, pandas
"""
from core.paths import ROOT, CATEGORY_FOLDERS

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, WebDriverException
from urllib3.exceptions import ReadTimeoutError
try:
    from selenium.common.exceptions import NoSuchDriverException
except ImportError:  # selenium < 4.10
    NoSuchDriverException = WebDriverException
from dataclasses import dataclass
import pandas as pd
import time
import undetected_chromedriver as uc   # real (non-headless) Chrome session; headless is refused by the site
import re
import datetime
import os
import sys
import logging
import subprocess
import tempfile
try:
    import msvcrt
except ImportError:  # non-Windows (tests on CI)
    msvcrt = None

HERE = str(ROOT)  # anchored via core.paths — not dirname(__file__)
logger = logging.getLogger(__name__)

CARD_SELECTOR = "li.cf.card"
NAME_LINK_SELECTOR = "a.js-sku-link.pic"
SPECS_SELECTOR = "div.card-content > p"
PRICE_SELECTOR = 'div.price a[data-e2e-testid="sku-price-link"]'
INSTALLMENTS_SELECTOR = "span.installments-label"
RATING_SELECTOR = "div.rating-with-count span"
REVIEWS_SELECTOR = "div.rating-with-count a:last-child"
NEXT_SELECTOR = "a.button.button-large.button-secondary.next"

# Markup-drift guard: minimum share of rows that must have a valid value.
# Only fields that are near-100% populated on a healthy day are guarded —
# Specs is ~30% empty for smartwatches and installments/ratings are
# legitimately absent on many products, so they can't be thresholded.
DRIFT_THRESHOLDS = {
    "Product": (0.90, NAME_LINK_SELECTOR),
    "Link": (0.90, NAME_LINK_SELECTOR),
    "Price_EUR": (0.80, PRICE_SELECTOR),
}

# Healthy catalogs are ~9–52 pages / ~450–2,500 unique products. When Skroutz
# leaves "next" clickable the loop used to wrap forever (2026-08-24: tablets
# 1,443 pages). Stop on repeated pages; abort if a catalog exceeds this ceiling
# or is thinner than one listing page (~50) — the 2026-08-25 URL-unchanged
# stop wrote 54-row CSVs and loaded as "success".
MAX_PAGES = 200
MAX_STALE_PAGES = 3
MIN_PRODUCTS = 200
PAGE_ADVANCE_SETTLE = 3
PAGE_ADVANCE_EXTRA = 12
CHROME_START_ATTEMPTS = 3
# Cross-process lock so the 4 parallel scrapers patch chromedriver.exe and
# launch Chrome one at a time (2026-10-04: sibling repatch deleted the exe
# mid-start -> NoSuchDriverException). Timeout prevents deadlock.
CHROME_START_LOCK = os.path.join(tempfile.gettempdir(), "skroutz_chrome_start.lock")
CHROME_START_LOCK_TIMEOUT = 180
# Keep Chrome working when its window is unfocused/occluded/behind other apps.
BACKGROUND_CHROME_ARGS = (
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling",
)
_CURRENT_CATEGORY = "unknown"  # set by scrape(); used for debug artifact names


@dataclass(frozen=True)
class ScraperConfig:
    category: str
    url: str
    folder: str
    file_prefix: str
    extract_memory_info: bool = False
    min_products: int = MIN_PRODUCTS


CONFIGS = {
    "phones": ScraperConfig(
        category="phones",
        url="https://www.skroutz.gr/c/40/kinhta-thlefwna.html",
        folder=CATEGORY_FOLDERS["phones"],
        file_prefix="skroutz_phones",
        extract_memory_info=True,
        min_products=400,
    ),
    "laptops": ScraperConfig(
        category="laptops",
        url="https://www.skroutz.gr/c/25/laptop.html",
        folder=CATEGORY_FOLDERS["laptops"],
        file_prefix="skroutz_laptops",
        min_products=800,
    ),
    "tablets": ScraperConfig(
        category="tablets",
        url="https://www.skroutz.gr/c/1105/tablet.html",
        folder=CATEGORY_FOLDERS["tablets"],
        file_prefix="skroutz_tablets",
        min_products=150,
    ),
    "smartwatches": ScraperConfig(
        category="smartwatches",
        url="https://www.skroutz.gr/c/1705/Smartwatches.html",
        folder=CATEGORY_FOLDERS["smartwatches"],
        file_prefix="skroutz_Smartwatches",
        min_products=800,
    ),
}


def _chrome_major():
    """Return the installed Chrome major version so undetected_chromedriver fetches the matching driver."""
    try:
        v = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command",
             r'(Get-Item "C:\Program Files\Google\Chrome\Application\chrome.exe").VersionInfo.ProductVersion'],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
        return int(v.split(".")[0])
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def parse_card(card, extract_memory_info=False):
    """
    Extract one product row from a listing-card element.

    Every field falls back to "N/A" individually so one broken sub-element
    doesn't lose the whole card; systemic selector breakage is caught by the
    markup-drift guard before the CSV is written.
    """
    # --- Product name & canonical link ---
    try:
        a = card.find_element(By.CSS_SELECTOR, NAME_LINK_SELECTOR)
        name = a.get_attribute("title").strip()
        href = a.get_attribute("href").strip()
        # Some hrefs are relative paths; ensure we always store a full URL
        full = href if href.startswith("http") else "https://www.skroutz.gr" + href
        link = full.split("?")[0]   # strip tracking params before storing
    except (WebDriverException, ReadTimeoutError, AttributeError) as e:
        logger.debug(f"Selector failed \"{NAME_LINK_SELECTOR}\": {e.__class__.__name__}: {e}")
        name = link = "N/A"

    # --- Short spec summary shown on the card ---
    try:
        specs = card.find_element(By.CSS_SELECTOR, SPECS_SELECTOR).text.strip()
    except (WebDriverException, ReadTimeoutError) as e:
        logger.debug(f"Selector failed \"{SPECS_SELECTOR}\": {e.__class__.__name__}: {e}")
        specs = "N/A"

    # --- RAM / Storage variants (phones only, e.g. "Μνήμη: 8/128GB, 8/256GB") ---
    # Try DOM elements first; fall back to full card text regex if not found
    memory_info = "N/A"
    if extract_memory_info:
        memory_xpath = ".//p[contains(text(), 'Μνήμη:')] | .//div[contains(text(), 'Μνήμη:')] | .//span[contains(text(), 'Μνήμη:')]"
        try:
            memory_els = card.find_elements(By.XPATH, memory_xpath)
            for el in memory_els:
                if "Μνήμη:" in el.text:
                    memory_info = el.text.strip()
                    break
        except (WebDriverException, ReadTimeoutError) as e:
            logger.debug(f"Selector failed \"{memory_xpath}\": {e.__class__.__name__}: {e}")
        if memory_info == "N/A":
            try:
                match = re.search(r"Μνήμη:\s*([^\n]+)", card.text)
                if match:
                    memory_info = match.group(0).strip()
            except (WebDriverException, ReadTimeoutError) as e:
                logger.debug(f"Memory_Info regex fallback failed: {e.__class__.__name__}: {e}")

    # --- Price ---
    # Stored raw (e.g. "1.800,00 €" → "1.800.00") so the cleaner handles formatting
    try:
        price_el = card.find_element(By.CSS_SELECTOR, PRICE_SELECTOR)
        price = (price_el.text.strip()
                 .replace(" ", "").replace(",", ".")
                 .replace("€", "").replace("από", "").strip())
    except (WebDriverException, ReadTimeoutError) as e:
        logger.debug(f"Selector failed \"{PRICE_SELECTOR}\": {e.__class__.__name__}: {e}")
        price = "N/A"

    # --- Installment plan ---
    # Example text: "44,10 €/μήνα σε 24 δόσεις" (44.10 €/month over 24 installments)
    per_month = all_installments = "N/A"
    try:
        inst_text = card.find_element(By.CSS_SELECTOR, INSTALLMENTS_SELECTOR).text.strip()
        # Group 1 = monthly amount (Greek decimal comma, e.g. "44,10")
        # Group 2 = number of installments (e.g. "24")
        match = re.search(r"([\d,.]+)\s*€?/μήνα σε (\d+)", inst_text)
        if match:
            per_month = match.group(1)
            all_installments = match.group(2)
    except (WebDriverException, ReadTimeoutError) as e:
        logger.debug(f"Selector failed \"{INSTALLMENTS_SELECTOR}\": {e.__class__.__name__}: {e}")

    # --- User rating & review count ---
    try:
        rating = card.find_element(By.CSS_SELECTOR, RATING_SELECTOR).text.strip()
    except (WebDriverException, ReadTimeoutError) as e:
        logger.debug(f"Selector failed \"{RATING_SELECTOR}\": {e.__class__.__name__}: {e}")
        rating = "N/A"

    # The reviews element sometimes renders count and rating joined by a newline
    # (e.g. "1\n0.0") — the count is always the first integer in the text.
    try:
        reviews_text = card.find_element(By.CSS_SELECTOR, REVIEWS_SELECTOR).text.strip()
        m = re.search(r"\d+", reviews_text)
        reviews = m.group(0) if m else "N/A"
    except (WebDriverException, ReadTimeoutError) as e:
        logger.debug(f"Selector failed \"{REVIEWS_SELECTOR}\": {e.__class__.__name__}: {e}")
        reviews = "N/A"

    row = {"Product": name, "Specs": specs}
    if extract_memory_info:
        row["Memory_Info"] = memory_info
    row.update({
        "Price_EUR": price,
        "Installments_per_month": per_month,
        "Installments_in_total": all_installments,
        "Rating": rating,
        "Reviews": reviews,
        "Link": link,
    })
    return row


# Chrome must give up on a page before selenium's 120 s HTTP read timeout,
# otherwise a hung load surfaces as urllib3 ReadTimeoutError (2026-10-31).
PAGE_LOAD_TIMEOUT = 60


def _load_page(driver, url, attempts=3, backoff=10):
    try:
        driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
    except (WebDriverException, ReadTimeoutError) as e:
        logger.warning(f"could not set page load timeout: {e}")
    for attempt in range(1, attempts + 1):
        try:
            driver.get(url)
            return
        except (WebDriverException, ReadTimeoutError, TimeoutError) as e:
            if attempt == attempts:
                raise
            logger.warning(f"Page load failed (attempt {attempt}/{attempts}): {e.__class__.__name__} — retrying in {backoff * attempt}s")
            time.sleep(backoff * attempt)


def _save_debug_artifacts(driver, category=None):
    """Screenshot + page HTML into logs/ so a 'no cards' failure shows what loaded."""
    try:
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        base = os.path.join(HERE, "logs", f"nocards_{category or _CURRENT_CATEGORY}_{stamp}")
        os.makedirs(os.path.dirname(base), exist_ok=True)
        try:
            driver.save_screenshot(base + ".png")
        except (WebDriverException, ReadTimeoutError) as e:
            logger.warning(f"debug screenshot failed: {e}")
        with open(base + ".html", "w", encoding="utf-8") as f:
            f.write(f"<!-- url: {getattr(driver, 'current_url', '?')} -->\n")
            f.write(driver.page_source or "")
        logger.error(f"No product cards - saved {base}.png/.html")
    except (OSError, WebDriverException, ReadTimeoutError) as e:
        logger.warning(f"could not save debug artifacts: {e}")


def _lazy_load_nudge(driver):
    """Cheap last try: scroll to trigger lazy-loaded listings, then re-check."""
    try:
        driver.execute_script(
            "window.scrollTo(0, document.body.scrollHeight);"
            "window.dispatchEvent(new Event('scroll'));"
        )
        time.sleep(2)
        driver.execute_script("window.scrollTo(0, 0);")
        WebDriverWait(driver, 10).until(
            EC.presence_of_all_elements_located((By.CSS_SELECTOR, CARD_SELECTOR))
        )
        return driver.find_elements(By.CSS_SELECTOR, CARD_SELECTOR)
    except (WebDriverException, ReadTimeoutError):
        return None


def _wait_for_cards(driver, attempts=3):
    for attempt in range(1, attempts + 1):
        try:
            WebDriverWait(driver, 15).until(
                EC.presence_of_all_elements_located((By.CSS_SELECTOR, CARD_SELECTOR))
            )
            return driver.find_elements(By.CSS_SELECTOR, CARD_SELECTOR)
        except TimeoutException:
            if attempt == attempts:
                cards = _lazy_load_nudge(driver)
                if cards:
                    logger.warning("Product cards appeared after lazy-load scroll nudge")
                    return cards
                _save_debug_artifacts(driver)
                raise
            logger.warning(f"No product cards after 15s (attempt {attempt}/{attempts}) — refreshing")
            driver.refresh()


def _run_date() -> str:
    return os.environ.get("PIPELINE_DATE") or datetime.date.today().isoformat()


def _dismiss_overlays(driver):
    """Cookie banners intercept Next clicks (08:00 thin scrapes: page 1 forever)."""
    for sel in (
        "#onetrust-accept-btn-handler",
        "#didomi-notice-agree-button",
        "button[data-testid='cookie-accept']",
    ):
        els = driver.find_elements(By.CSS_SELECTOR, sel)
        if not isinstance(els, list):
            continue
        for el in els:
            try:
                el.click()
                time.sleep(0.4)
                return
            except (WebDriverException, ReadTimeoutError):
                continue


def _absolute_href(href: str) -> str:
    href = (href or "").strip()
    if not href or href.startswith("javascript:"):
        return ""
    if href.startswith("http"):
        return href
    return "https://www.skroutz.gr" + href


def _goto_next_page(driver, attempts=3):
    """Advance via the Next link href. Click is intercepted by overlays; GET is not."""
    for attempt in range(1, attempts + 1):
        try:
            next_btn = WebDriverWait(driver, 10).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, NEXT_SELECTOR))
            )
        except TimeoutException:
            if not driver.find_elements(By.CSS_SELECTOR, NEXT_SELECTOR):
                return False
            if attempt == attempts:
                logger.warning("Next button present but never in the DOM — treating as last page.")
                return False
            logger.warning(f"Next button missing (attempt {attempt}/{attempts}) — retrying")
            continue
        href = _absolute_href(next_btn.get_attribute("href"))
        try:
            if href:
                time.sleep(1.2)
                _load_page(driver, href)
                return True
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", next_btn)
            time.sleep(1.2)
            driver.execute_script("arguments[0].click();", next_btn)
            return True
        except (WebDriverException, ReadTimeoutError) as e:
            if attempt == attempts:
                raise
            logger.warning(f"Next-page advance failed (attempt {attempt}/{attempts}): {e.__class__.__name__} — retrying")
            time.sleep(3)
    return False


def _page_number(url: str):
    """Value of the ?page= query param (1 if absent), None if unparsable."""
    from urllib.parse import parse_qs, urlparse
    try:
        vals = parse_qs(urlparse(url or "").query).get("page")
        return int(vals[0]) if vals else 1
    except (ValueError, TypeError):
        return None


def _with_page(url: str, page: int) -> str:
    """Same URL with ?page=<page>, other query params preserved."""
    from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
    parts = urlparse(url)
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
    q.append(("page", str(page)))
    return urlunparse(parts._replace(query=urlencode(q)))


_TOTAL_RE = re.compile(r"(\d{1,3}(?:\.\d{3})*|\d+)\s+(?:προϊόντα|αποτελέσματα)")


def _listing_total(driver):
    """Total product count Skroutz shows on the listing (best effort, else None)."""
    try:
        text = driver.find_element(By.TAG_NAME, "body").text or ""
    except (WebDriverException, ReadTimeoutError):
        return None
    m = _TOTAL_RE.search(text if isinstance(text, str) else "")
    return int(m.group(1).replace(".", "")) if m else None


def _card_links(driver):
    """Canonical listing URLs currently on the page — used to detect a real page change."""
    links = []
    for card in driver.find_elements(By.CSS_SELECTOR, CARD_SELECTOR):
        try:
            href = card.find_element(By.CSS_SELECTOR, NAME_LINK_SELECTOR).get_attribute("href") or ""
            href = href.split("?")[0]
            if href and not href.startswith("http"):
                href = "https://www.skroutz.gr" + href
            if href:
                links.append(href)
        except (WebDriverException, ReadTimeoutError):
            continue
    return links


def _wait_for_page_advance(driver, seen_links):
    """After a next-click, wait until an unseen product link appears.

    Returns True if the listing advanced. A False return is not end-of-catalog
    by itself — the scrape loop still counts a stale page.
    """
    time.sleep(PAGE_ADVANCE_SETTLE)
    deadline = time.monotonic() + PAGE_ADVANCE_EXTRA
    while True:
        if any(link not in seen_links for link in _card_links(driver)):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


class _chrome_start_lock:
    """Cross-process mutex (msvcrt byte lock on a file in %TEMP%), held until
    uc.Chrome() returns. Gives up after CHROME_START_LOCK_TIMEOUT and proceeds
    unlocked (the retry loop still covers the race), so it can never deadlock.
    The OS releases the lock automatically if the holder process dies."""

    def __enter__(self):
        self.fh = None
        if msvcrt is None:
            return self
        deadline = time.monotonic() + CHROME_START_LOCK_TIMEOUT
        try:
            fh = open(CHROME_START_LOCK, "a+b")
        except OSError as e:
            logger.warning(f"chrome start lock unavailable ({e}) - starting unlocked")
            return self
        while True:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                self.fh = fh
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    logger.warning("chrome start lock timeout - starting unlocked")
                    fh.close()
                    return self
                time.sleep(0.5)

    def __exit__(self, *exc):
        if self.fh is not None:
            try:
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self.fh.close()
            self.fh = None
        return False


def _start_chrome(options):
    """Launch Chrome, retrying the undetected-chromedriver patcher race.

    Four scrapers share one patched chromedriver.exe. A sibling still renaming
    that file raises FileExistsError (WinError 183) and used to abort the
    whole scrape (2026-08-24 second attempt).
    """
    last_err = None
    for attempt in range(1, CHROME_START_ATTEMPTS + 1):
        try:
            with _chrome_start_lock():
                return uc.Chrome(options=options, version_main=_chrome_major() or None)
        except (FileExistsError, PermissionError, NoSuchDriverException, OSError) as e:
            last_err = e
            logger.warning(
                f"chromedriver patch race (attempt {attempt}/{CHROME_START_ATTEMPTS}): "
                f"{e} — retrying in {2 * attempt}s"
            )
            time.sleep(2 * attempt)
    raise last_err


def _collect_new_rows(page_rows, seen_links):
    """Keep unseen rows from one listing page. Returns (kept, new_unique_count).

    Duplicate links (pagination wraparound) are dropped. N/A links are kept so
    the markup-drift guard still sees them, but they do not count as progress.
    """
    kept = []
    new_count = 0
    for row in page_rows:
        link = row.get("Link") or "N/A"
        if link != "N/A" and link in seen_links:
            continue
        kept.append(row)
        if link != "N/A":
            seen_links.add(link)
            new_count += 1
    return kept, new_count


def _check_markup_drift(df, category):
    """
    Detect systemic selector breakage: if a guarded field is below its valid-rate
    threshold, the day's data is garbage — refuse to write it and exit non-zero
    so the pipeline aborts loudly instead of loading a day of NULLs.
    """
    if df.empty:
        logger.error(f"[{category}] 0 products scraped — aborting without writing a CSV.")
        sys.exit(1)

    failures = []
    for col, (threshold, selector) in DRIFT_THRESHOLDS.items():
        s = df[col].astype(str)
        if col == "Price_EUR":
            valid = s.str.contains(r"\d", regex=True)   # "N/A" has no digit
        else:
            valid = s.ne("N/A") & s.str.len().gt(0)
        rate = valid.mean()
        if rate < threshold:
            failures.append((col, rate, threshold, selector))

    if failures:
        for col, rate, threshold, selector in failures:
            logger.error(
                f"[{category}] markup drift: only {rate:.0%} of {len(df)} rows have a valid "
                f"'{col}' (threshold {threshold:.0%}) — selector likely broken: \"{selector}\""
            )
        logger.error(f"[{category}] refusing to write garbage CSV — exiting non-zero.")
        sys.exit(1)


def scrape(cfg: ScraperConfig):
    # Log to console only — scrapers.run_all redirects each scraper subprocess's
    # stdout/stderr into logs/<category>_<date>.log (append mode),
    # so a second, truncated-every-run root-level log file was pure duplication.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler()],
    )

    # --headless is intentionally omitted — headless Chrome is refused by the site
    global _CURRENT_CATEGORY
    _CURRENT_CATEGORY = cfg.category
    options = uc.ChromeOptions()
    options.add_argument("--disable-gpu")
    for arg in BACKGROUND_CHROME_ARGS:
        options.add_argument(arg)
    # Opt-in: SKROUTZ_OFFSCREEN=1 parks the window off-screen at a desktop size
    # (normal layout, never steals the screen). Default keeps it visible.
    if os.environ.get("SKROUTZ_OFFSCREEN") == "1":
        options.add_argument("--window-position=-2400,0")
        options.add_argument("--window-size=1400,1000")

    driver = _start_chrome(options)
    try:
        _load_page(driver, cfg.url)
        _dismiss_overlays(driver)

        products = []
        seen_links: set[str] = set()
        stale_pages = 0
        page = 1
        expected_total = _listing_total(driver)
        if expected_total:
            logger.info(f"[{cfg.category}] Skroutz reports {expected_total} products")

        while True:
            if page > MAX_PAGES:
                logger.error(
                    f"[{cfg.category}] hit MAX_PAGES={MAX_PAGES} — pagination runaway, aborting"
                )
                sys.exit(1)

            logger.info(f"Σελίδα {page}…")
            cards = _wait_for_cards(driver)
            page_rows = [
                parse_card(card, extract_memory_info=cfg.extract_memory_info)
                for card in cards
            ]
            kept, new_on_page = _collect_new_rows(page_rows, seen_links)
            products.extend(kept)

            # Stale only when the page loaded cards and every link was already seen.
            if cards and new_on_page == 0:
                stale_pages += 1
                logger.warning(
                    f"[{cfg.category}] page {page} added 0 new products "
                    f"({stale_pages} consecutive)"
                )
                if stale_pages >= MAX_STALE_PAGES:
                    logger.info("No new products on consecutive pages — done.")
                    break
            else:
                stale_pages = 0

            prev_url = getattr(driver, "current_url", "") or ""
            prev_num = _page_number(prev_url)
            if not _goto_next_page(driver):
                logger.info("Τέλος σελίδων.")
                break
            if not _wait_for_page_advance(driver, seen_links):
                retry_url = _with_page(prev_url or cfg.url, page + 1)
                logger.warning(
                    f"[{cfg.category}] listing did not advance after next click — "
                    f"reloading expected page {page + 1}: {retry_url}"
                )
                _load_page(driver, retry_url)
                _dismiss_overlays(driver)
                if not _wait_for_page_advance(driver, seen_links):
                    logger.warning(
                        f"[{cfg.category}] page {page + 1} still not advanced after reload"
                    )
            new_num = _page_number(getattr(driver, "current_url", "") or "")
            if prev_num is not None and new_num is not None and new_num <= prev_num:
                logger.info(
                    f"[{cfg.category}] next page number did not increase "
                    f"({prev_num} -> {new_num}) — pagination wrapped, done."
                )
                break
            page += 1

        raw_df = pd.DataFrame(products)
        # Drift guard runs BEFORE dedup: N/A links would otherwise collapse to one row.
        _check_markup_drift(raw_df, cfg.category)
        df = raw_df.drop_duplicates(subset="Link", keep="first")
        if expected_total:
            logger.info(
                f"[{cfg.category}] scraped {len(df)} unique / Skroutz reports {expected_total} "
                f"({len(df) / expected_total:.0%}) over {page} pages"
            )
        if len(df) < cfg.min_products:
            logger.error(
                f"[{cfg.category}] only {len(df)} unique products "
                f"(min {cfg.min_products}) — refusing to write a partial scrape"
            )
            sys.exit(1)

        # Save raw data; date-stamp prevents overwrites and enables historical comparison
        output_folder = os.path.join(HERE, cfg.folder)
        os.makedirs(output_folder, exist_ok=True)
        today = _run_date()
        full_path = os.path.join(output_folder, f"{cfg.file_prefix}_{today}.csv")
        tmp_path = full_path + ".tmp"
        df.to_csv(tmp_path, index=False, encoding="utf-8-sig")   # utf-8-sig for Excel compatibility with Greek text
        os.replace(tmp_path, full_path)   # atomic: never leave a half-written CSV
        logger.info(f"Αποθηκεύτηκε: {full_path} | {len(df)} προϊόντα")
    finally:
        driver.quit()   # always release Chrome, even if an exception occurs mid-scrape
