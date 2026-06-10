import re
import csv
import os
import logging
import asyncio
from datetime import datetime
from playwright.async_api import async_playwright, Page

try:
    from amazoncaptcha import AmazonCaptcha
except ImportError:
    AmazonCaptcha = None

from dotenv import load_dotenv
import sys
from tqdm.auto import tqdm

load_dotenv()

THIS_DIR = os.path.dirname(os.path.abspath(__file__))

MAX_SELLERS = 20
ZIP_CHANGE_TIMEOUT = 12
BASE_URL = 'https://www.amazon.com'
HEADLESS = False

# ─────────────────────────────────────────────────────────────────────────────
# FILES
# ─────────────────────────────────────────────────────────────────────────────

ASINS_FILE = os.path.join(THIS_DIR, "asins.txt")
ZIPS_FILE = os.path.join(THIS_DIR, "zips.txt")

# ─────────────────────────────────────────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def read_lines(path, pattern, transform=None):
    results = []
    with open(path, "r") as f:
        for line in f:
            value = line.strip()
            if pattern.match(value):
                if transform:
                    value = transform(value)
                results.append(value)
    return results

# ─────────────────────────────────────────────────────────────────────────────
# INPUT DATA
# ─────────────────────────────────────────────────────────────────────────────

TARGET_ASINS = read_lines(
    ASINS_FILE,
    re.compile(r'^[A-Z0-9]{10}$')
)

ZIP_CODES = read_lines(
    ZIPS_FILE,
    re.compile(r'^\d{1,5}$'),
    transform=lambda z: z.zfill(5)
)

# ─────────────────────────────────────────────────────────────────────────────
# LOGGING SETUP
# ─────────────────────────────────────────────────────────────────────────────

os.makedirs('logReports', exist_ok=True)
day = datetime.now().strftime('%Y-%m-%d')

log_file_path = os.path.join(
    'logReports',
    f'price_monitor_{day}.log'
)

logger = logging.getLogger()
logger.setLevel(logging.INFO)
formatter = logging.Formatter(
    '%(asctime)s  %(levelname)-8s  %(message)s'
)
logger.handlers.clear()

console_handler = logging.StreamHandler(sys.stdout)
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(formatter)

file_handler = logging.FileHandler(
    log_file_path,
    mode='a',
    encoding='utf-8'
)
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(formatter)

logger.addHandler(console_handler)
logger.addHandler(file_handler)
logger.info("Logger initialized successfully")

# ─────────────────────────────────────────────────────────────────────────────
# CSV SETUP
# ─────────────────────────────────────────────────────────────────────────────

today = datetime.now().strftime('%Y-%m-%d')
RESULT_FILE = f'crawling_reports_{today}.csv'

ROW_FIELDS = ['zip_code', 'asin', 'zip_crawl_ts']
for i in range(1, MAX_SELLERS + 1):
    ROW_FIELDS.extend([
        f'seller_{i}',
        f'seller_id_{i}',
        f'seller_url_{i}',
        f'price_{i}',
        f'delivery_date_{i}',
        f'rating_{i}',
        f'availability_{i}',
    ])

def csv_creation(filename, row_fields):
    if not os.path.exists(filename) or os.stat(filename).st_size == 0:
        with open(filename, 'w', newline='', encoding='utf-8') as f:
            csv.DictWriter(f, fieldnames=row_fields).writeheader()
    logger.info(f'CSV ready: {filename}')

async def csv_write(filename, row_fields, row):
    with open(filename, 'a', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=row_fields)
        writer.writerow(row)

csv_creation(RESULT_FILE, ROW_FIELDS)

# ─────────────────────────────────────────────────────────────────────────────
# ASIN PROCESS COUNTER
# ─────────────────────────────────────────────────────────────────────────────

processed_asins_count = 0
processed_asins_lock = asyncio.Lock()

# ─────────────────────────────────────────────────────────────────────────────
# JS SNIPPETS
# ─────────────────────────────────────────────────────────────────────────────

JS_ZIP_CHANGE_SIMPLE = """
(async (zip) => {
    try {
        const res = await fetch(
            "/portal-migration/hz/glow/address-change?actionSource=glow",
            {
                method: "POST",
                credentials: "include",
                headers: {
                    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "x-requested-with": "XMLHttpRequest"
                },
                body: `zipCode=${zip}&locationType=LOCATION_INPUT`
            }
        );
        const data = await res.json();
        return { success: data.successful === 1, data: data };
    } catch (e) {
        return { success: false, error: e.toString() };
    }
})
"""

def _aod_js(asin: str) -> str:
    return f"""
        if(document.getElementById('responseElement'))
            document.getElementById('responseElement').remove();

        fetch(
            'https://www.amazon.com/gp/product/ajax/aodAjaxMain/ref=dp_aod_NEW_mbc?asin={asin}&m=&qid=&smid=&sourcecustomerorglistid=&sourcecustomerorglistitemid=&sr=&pc=dp',
            {{
                headers: {{
                    'accept': 'text/html,*/*',
                    'accept-language': 'en-US,en;q=0.9',
                    'x-requested-with': 'XMLHttpRequest'
                }},
                credentials: 'include'
            }}
        )
        .then(r => r.text())
        .then(html => {{
            let el = document.createElement('div');
            el.id = 'responseElement';
            el.innerHTML = html;
            document.body.appendChild(el);
        }});
    """

def _main_js(asin: str) -> str:
    return f"""
        if(document.getElementById('productPageElement'))
            document.getElementById('productPageElement').remove();

        fetch(
            'https://www.amazon.com/dp/{asin}',
            {{
                headers: {{
                    'accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                    'accept-language': 'en-US,en;q=0.9',
                    'cache-control': 'no-cache'
                }},
                method: 'GET',
                mode: 'cors',
                credentials: 'include'
            }}
        )
        .then(r => r.text())
        .then(html => {{
            let el = document.createElement('div');
            el.id = 'productPageElement';
            el.innerHTML = html;
            document.body.appendChild(el);
        }});
    """
# ─────────────────────────────────────────────────────────────────────────────
# PAGE UTILS
# ─────────────────────────────────────────────────────────────────────────────

async def safe_reload(page: Page, timeout: int = 10):
    try:
        await asyncio.wait_for(page.reload(), timeout=timeout)
        await page.wait_for_load_state("domcontentloaded", timeout=8000)
        return True
    except Exception as e:
        logger.error(f"Reload failed: {e}")
        return False

async def change_zip(page: Page, zip_code):
    zip_code = str(zip_code).zfill(5)
    try:
        result = await asyncio.wait_for(
            page.evaluate(JS_ZIP_CHANGE_SIMPLE, zip_code),
            timeout=15
        )
    except asyncio.TimeoutError:
        logger.error("[AJAX ZIP] evaluate() timed out")
        await safe_reload(page)
        return False
    except Exception as e:
        logger.exception(f"[AJAX ZIP] evaluate failed: {e}")
        await safe_reload(page)
        return False

    if not result or not result.get("success"):
        logger.error(f"[AJAX ZIP] ZIP update failed for {zip_code}")
        await safe_reload(page)
        return False

    logger.info(f"[AJAX ZIP] Successfully updated ZIP to {zip_code}")
    reload_ok = await safe_reload(page)
    if not reload_ok:
        logger.error("[AJAX ZIP] Reload after ZIP change failed")
        return False
    await asyncio.sleep(1)
    logger.info("[AJAX ZIP] Page loaded successfully after ZIP change")
    return True

async def verify_zip(page: Page, zip_code: str) -> bool:
    try:
        await asyncio.sleep(1)
        el = await page.wait_for_selector('#glow-ingress-line2', timeout=5000)
        if el is None:
            logger.error('[verify_zip] ZIP element not found')
            return False
        current_zip_text = await el.text_content() or ''
        match = re.search(r'\b(\d{5})\b', current_zip_text)
        if not match:
            logger.error(f"[verify_zip] ZIP not found in text: {current_zip_text}")
            return False
        current_zip_code = match.group(1)
        logger.info(f'Current zip {zip_code} and page zip {current_zip_code}')
        return str(zip_code).strip() == str(current_zip_code).strip()
    except Exception as e:
        logger.error(f'ZIP verify error: {e}', exc_info=True)
        return False

async def solve_captcha(page: Page):
    if AmazonCaptcha is None:
        logger.warning("AmazonCaptcha library not installed")
        return
    try:
        img = await page.wait_for_selector('img[src*="captcha"]', timeout=8000)
        solution = AmazonCaptcha.fromlink(await img.get_attribute('src')).solve(keep_logs=True)
        captcha_input = await page.wait_for_selector('#captchacharacters', timeout=8000)
        await captcha_input.type(solution)
        captcha_button = await page.wait_for_selector('button[type="submit"]', timeout=8000)
        await captcha_button.click()
        logger.info(f'Captcha solved: {solution}')
    except Exception:
        pass

# ─────────────────────────────────────────────────────────────────────────────
# DATA FETCH
# ─────────────────────────────────────────────────────────────────────────────

async def get_aod_data(page: Page, asin: str):
    try:
        for zip_code in ZIP_CODES:
            logger.info(f"Processing ASIN {asin} | ZIP {zip_code}")
            changed = await change_zip(page, zip_code)
            if not changed:
                continue
            verified = await verify_zip(page, zip_code)
            if not verified:
                continue

            await page.evaluate(_aod_js(asin))
            await page.wait_for_selector('#responseElement', timeout=15000)
            await page.wait_for_selector('#aod-offer', timeout=15000)

            results = await page.evaluate("""
() => {
    const data = [];
    const offers = document.querySelectorAll('#aod-offer');
    offers.forEach(offer => {
        let seller = null;
        const sellerEl = offer.querySelector('#aod-offer-soldBy a') || offer.querySelector('.a-size-small.a-link-normal');
        if (sellerEl) seller = sellerEl.textContent.trim();

        let sellerUrl = null;
        let sellerId = null;
        if (sellerEl && sellerEl.href) {
            sellerUrl = sellerEl.href;
            const idMatch = sellerUrl.match(/seller=([A-Z0-9]+)/);
            if (idMatch) sellerId = idMatch[1];
        }

        let price = null;
        const whole = offer.querySelector('.a-price-whole');
        const fraction = offer.querySelector('.a-price-fraction');
        if (whole && fraction) price = whole.textContent.replace(/[^\\d]/g,'') + '.' + fraction.textContent.replace(/[^\\d]/g,'');

        let deliveryDate = null;
        const deliveryEl = offer.querySelector('[data-csa-c-delivery-type="delivery"]');
        if (deliveryEl) deliveryDate = deliveryEl.textContent.trim();

        let rating = null;
        const ratingEl = offer.querySelector('[id^="seller-rating-count"]');
        if (ratingEl) rating = ratingEl.textContent.trim();

        data.push({seller, seller_id: sellerId, seller_url: sellerUrl, price_str: price, delivery_date: deliveryDate, rating});
    });
    return data;
}
""")
            await page.evaluate(_main_js(asin))
            await page.wait_for_selector('#productPageElement', timeout=15000)

            availability_text = await page.evaluate("""() => {
            const availabilityDiv = document.querySelector('#availability');

            if (!availabilityDiv)
                return null;

            return availabilityDiv.innerText.trim();
        }""")
            
            print(f'Availability: {availability_text}')

            row = {
                'zip_code': zip_code,
                'asin': asin,
                'zip_crawl_ts': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            }

            seller_index = 1
            for item in results:
                if seller_index > MAX_SELLERS:
                    break
                row[f'seller_{seller_index}'] = item.get("seller")
                row[f'seller_id_{seller_index}'] = item.get("seller_id")
                row[f'seller_url_{seller_index}'] = item.get("seller_url")
                row[f'price_{seller_index}'] = item.get("price_str")
                row[f'delivery_date_{seller_index}'] = item.get("delivery_date")
                row[f'rating_{seller_index}'] = item.get("rating")
                row[f'availability_{seller_index}'] = availability_text
                seller_index += 1

            await csv_write(RESULT_FILE, ROW_FIELDS, row)
            logger.info(f"Saved data for ASIN {asin} | ZIP {zip_code}")

    except Exception as e:
        logger.error(f'AOD fetch error for {asin}: {e}', exc_info=True)

# ─────────────────────────────────────────────────────────────────────────────
# ASIN PROCESS
# ─────────────────────────────────────────────────────────────────────────────

async def process_asin(p, asin):
    global processed_asins_count
    browser = await p.chromium.launch(headless=HEADLESS)
    context = await browser.new_context()
    page = await context.new_page()

    try:
        await page.goto("https://www.amazon.com", timeout=60000)
        await solve_captcha(page)
        await asyncio.sleep(3)
        logger.info(f"Processing ASIN: {asin}")
        await get_aod_data(page, asin)

        async with processed_asins_lock:
            processed_asins_count += 1
            logger.info(f"ASIN processed successfully: {asin} | Total Processed: {processed_asins_count}")

    except Exception as e:
        logger.error(f"Process ASIN failed for {asin}: {e}", exc_info=True)
    finally:
        await browser.close()

# ─────────────────────────────────────────────────────────────────────────────
# UTILITIES
# ─────────────────────────────────────────────────────────────────────────────

def chunk_list(lst, size):
    for i in range(0, len(lst), size):
        yield lst[i:i + size]

async def prime_non_prime_crawl(target_asins):
    async with async_playwright() as p:
        for asin_batch in tqdm(chunk_list(target_asins, 15), desc="Processing ASIN batches"):
            tasks = [asyncio.create_task(process_asin(p, asin)) for asin in asin_batch]
            await asyncio.gather(*tasks)

        logger.info("="*60)
        logger.info(f"TOTAL ASINS PROVIDED  : {len(target_asins)}")
        logger.info(f"TOTAL ASINS PROCESSED: {processed_asins_count}")
        logger.info("="*60)

# ─────────────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    logger.info("Script started")
    asyncio.run(prime_non_prime_crawl(TARGET_ASINS))
    logger.info("Script completed")