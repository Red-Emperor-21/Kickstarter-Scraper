"""Kickstarter GraphQL story scraper — GitHub Actions version (v3)."""
import argparse
import os
import re
import glob
import time
import random
import shutil
import subprocess
from urllib.parse import urlparse

import pandas as pd
import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from pyvirtualdisplay import Display

# ── CLI args ─────────────────────────────────────────────────
parser = argparse.ArgumentParser()
parser.add_argument('--chunk-id',   type=int, required=True)
parser.add_argument('--chunk-size', type=int, default=2500)
parser.add_argument('--url-csv',    type=str, default='urls.csv.gz')
parser.add_argument('--output-dir', type=str, default='outputs')
args = parser.parse_args()

CHUNK_ID   = args.chunk_id
CHUNK_SIZE = args.chunk_size
BATCH_SIZE = 200          # driver restart interval (GraphQL browser barely leaks)
SAVE_EVERY = 25
RATE_WAITS = [300, 600, 900, 1800]   # escalating waits when rate-limited (sec)

os.makedirs(args.output_dir, exist_ok=True)
start_idx = CHUNK_ID * CHUNK_SIZE
end_idx   = start_idx + CHUNK_SIZE
urls_df   = pd.read_csv(args.url_csv)
URLS      = urls_df['url'][start_idx:end_idx].tolist()
print(f'Chunk {CHUNK_ID}: rows {start_idx}-{end_idx-1} | {len(URLS)} URLs')

# ── Stagger job starts so 20 runners don't hit KS in the same second ──
stagger = (CHUNK_ID % 20) * 45
print(f'Staggering start by {stagger}s')
time.sleep(stagger)

# ── Virtual display ──────────────────────────────────────────
display = Display(visible=0, size=(1920, 1080))
display.start()

# ── Chrome management ────────────────────────────────────────
def detect_chrome_major():
    out = subprocess.check_output(['/usr/bin/google-chrome', '--version']).decode()
    return int(re.search(r'(\d+)\.', out).group(1))

CHROME_MAJOR = detect_chrome_major()
print(f'Detected Chrome major version: {CHROME_MAJOR}')

def cleanup_chrome():
    """Kill zombie Chrome processes and clear temp profiles.
    Prevents the cumulative leak that killed jobs at ~47 restarts."""
    for name in ['chrome', 'chromedriver', 'undetected_chromedriver']:
        subprocess.run(['pkill', '-9', '-f', name], capture_output=True)
    time.sleep(2)
    for pattern in ['/tmp/.com.google.Chrome*', '/tmp/uc_*', '/tmp/tmp*chrome*']:
        for path in glob.glob(pattern):
            shutil.rmtree(path, ignore_errors=True)

def make_driver():
    opts = uc.ChromeOptions()
    opts.add_argument('--no-sandbox')
    opts.add_argument('--disable-dev-shm-usage')
    opts.add_argument('--window-size=1920,1080')
    return uc.Chrome(
        options=opts,
        use_subprocess=True,
        browser_executable_path='/usr/bin/google-chrome',
        version_main=CHROME_MAJOR,
    )

def safe_make_driver(retries=3):
    for attempt in range(retries):
        try:
            cleanup_chrome()
            return make_driver()
        except Exception as e:
            print(f'  ⚠️ Driver launch failed: {str(e)[:200]}')
            time.sleep(20 * (attempt + 1))
    raise RuntimeError('Could not launch Chrome after retries')

def quit_driver(driver):
    try:
        driver.quit()
    except Exception:
        pass

# ── Session / GraphQL helpers ────────────────────────────────
def accept_cookies_and_wait(driver):
    try:
        btn = WebDriverWait(driver, 6).until(
            EC.element_to_be_clickable((By.XPATH,
                "//button[contains(text(), 'Accept all') or contains(text(), 'Confirm')]"
            ))
        )
        btn.click()
        time.sleep(2)
    except Exception:
        pass

STORY_QUERY = """
query ProjectStory($slug: String!) {
  project(slug: $slug) {
    story(assetWidth: 680)
    risks
    creator {
      name
      biography
    }
  }
}
"""

def init_gql_session(driver):
    driver.get('https://www.kickstarter.com/discover')
    time.sleep(4)
    accept_cookies_and_wait(driver)
    token = driver.execute_script(
        "return document.querySelector('meta[name=\"csrf-token\"]')?.content"
    )
    if not token:
        raise RuntimeError('No CSRF token — session not established')
    print(f'  🔑 Session ready, token: {token[:25]}...')
    return token

def gql(driver, csrf_token, query, variables):
    """Never throws — block pages / network errors come back as data."""
    return driver.execute_script("""
        try {
            const res = await fetch("https://www.kickstarter.com/graph", {
                method: "POST",
                headers: {
                    "content-type": "application/json",
                    "x-csrf-token": arguments[0]
                },
                credentials: "include",
                body: JSON.stringify({ query: arguments[1], variables: arguments[2] })
            });
            const text = await res.text();
            try { return JSON.parse(text); }
            catch { return {"__http_status": res.status, "__body": text.slice(0, 200)}; }
        } catch (e) {
            return {"__fetch_error": String(e)};
        }
    """, csrf_token, query, variables)

def strip_html(html):
    if not html:
        return ''
    text = re.sub(r'<(br|/p|/div|/h[1-6]|/li)[^>]*>', '\n', html, flags=re.I)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'[ \t]+', ' ', text)
    return re.sub(r'\n\s*\n+', '\n\n', text).strip()

def get_story_and_creator(driver, csrf_token, project_url):
    """Returns dict on success, 'DELETED', 'RATELIMIT', or None."""
    parts = urlparse(project_url).path.strip('/').split('/')
    slug  = f'{parts[1]}/{parts[2]}'

    result = gql(driver, csrf_token, STORY_QUERY, {"slug": slug})

    if not result:
        return None
    if '__http_status' in result or '__fetch_error' in result:
        print(f'  Rate-limited/blocked: {str(result)[:100]}')
        return 'RATELIMIT'
    if 'errors' in result:
        print(f'  GraphQL error: {str(result["errors"])[:200]}')
        return None

    proj = (result.get('data') or {}).get('project')
    if proj is None:
        return 'DELETED'

    creator = proj.get('creator') or {}
    story   = strip_html(proj.get('story', ''))
    risks   = strip_html(proj.get('risks', ''))
    bio     = strip_html(creator.get('biography', ''))

    return {
        'url': project_url,
        'campaign_text': (story + '\n\n--- RISKS AND CHALLENGES ---\n\n' + risks) if risks else story,
        'creator_text':  f"{creator.get('name','')}\n\n{bio}".strip(),
        'note': '' if story else 'story_empty;',
    }

# ── Main loop ────────────────────────────────────────────────
def run(url_list, driver, csrf_token, all_rows, deleted, failed, tag=''):
    for i, url in enumerate(url_list):
        print(f'\n[{tag}{i+1}/{len(url_list)}] {url}')

        try:
            if i > 0 and i % BATCH_SIZE == 0:
                print('🔄 Scheduled driver restart...')
                quit_driver(driver)
                time.sleep(random.uniform(10, 20))
                driver = safe_make_driver()
                csrf_token = init_gql_session(driver)

            # Rate-limit = wait and retry SAME url; don't burn through the list
            row = None
            for attempt, wait in enumerate([0] + RATE_WAITS):
                if wait:
                    print(f'  ⏳ Rate-limited — waiting {wait//60} min '
                          f'(attempt {attempt}/{len(RATE_WAITS)})...')
                    time.sleep(wait)
                    quit_driver(driver)
                    driver = safe_make_driver()
                    csrf_token = init_gql_session(driver)
                row = get_story_and_creator(driver, csrf_token, url)
                if row != 'RATELIMIT':
                    break

            if row == 'RATELIMIT':
                print('  ❌ Still rate-limited after all waits')
                failed.append({'url': url, 'reason': 'rate_limit'})
            elif row == 'DELETED':
                print('  🗑️ Project removed — skipping permanently')
                deleted.append({'url': url})
            elif row is None:
                print('  ❌ Failed')
                failed.append({'url': url, 'reason': 'gql_error'})
            else:
                all_rows.append(row)
                print(f"  ✅ campaign: {len(row['campaign_text'])} chars | "
                      f"creator: {len(row['creator_text'])} chars")

        except Exception as e:
            print(f'  ❌ Exception: {type(e).__name__}: {str(e)[:150]}')
            failed.append({'url': url, 'reason': type(e).__name__})
            quit_driver(driver)
            time.sleep(random.uniform(10, 20))
            driver = safe_make_driver()
            csrf_token = init_gql_session(driver)

        if (i + 1) % SAVE_EVERY == 0:
            pd.DataFrame(all_rows).to_csv(
                f'{args.output_dir}/story_chunk{CHUNK_ID}_progress.csv', index=False)

        time.sleep(random.uniform(4.0, 7.0))   # ~10 req/min: under the quota
    return driver, csrf_token

all_rows, deleted, failed = [], [], []
driver = safe_make_driver()
csrf_token = init_gql_session(driver)
driver, csrf_token = run(URLS, driver, csrf_token, all_rows, deleted, failed)

# Retry pass for transient failures (rate_limit rows get a second chance too)
if failed:
    retry_list = [f['url'] for f in failed]
    failed = []
    print(f'\nRetrying {len(retry_list)} URLs after 120s...')
    time.sleep(120)
    quit_driver(driver)
    driver = safe_make_driver()
    csrf_token = init_gql_session(driver)
    driver, csrf_token = run(retry_list, driver, csrf_token, all_rows, deleted, failed, tag='Retry ')

quit_driver(driver)

pd.DataFrame(all_rows).to_csv(f'{args.output_dir}/story_chunk{CHUNK_ID}.csv', index=False)
pd.DataFrame(deleted).to_csv(f'{args.output_dir}/deleted_chunk{CHUNK_ID}.csv', index=False)
pd.DataFrame(failed).to_csv(f'{args.output_dir}/failed_chunk{CHUNK_ID}.csv', index=False)

print(f"\n{'='*55}")
print(f'Chunk {CHUNK_ID}: scraped={len(all_rows)} deleted={len(deleted)} failed={len(failed)}')
print(f"{'='*55}")

if len(URLS) > 0 and len(all_rows) / len(URLS) < 0.5:
    raise SystemExit('More than half the chunk failed — investigate before more waves')