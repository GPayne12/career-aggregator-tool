import re
import html as html_lib
import time
import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from bs4 import BeautifulSoup
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse
import logging
from typing import Callable, List, Dict, Optional, Tuple

from discover import boards_on_page, hireology_jobs, oracle_page, oracle_parts, workday_parts

logger = logging.getLogger(__name__)


def find_career_url(company_name: str) -> Optional[str]:
    """Find a career URL for a company using Clearbit domain lookup + pattern probing."""
    from urllib.parse import quote_plus

    # 1. Get the company's domain from Clearbit autocomplete (free, no auth)
    domain = None
    try:
        resp = requests.get(
            f"https://autocomplete.clearbit.com/v1/companies/suggest?query={quote_plus(company_name)}",
            headers={'User-Agent': 'Mozilla/5.0'},
            timeout=10,
        )
        if resp.status_code == 200:
            results = resp.json()
            if results:
                domain = results[0].get('domain')
    except Exception as e:
        logger.warning(f"Clearbit lookup failed for {company_name}: {e}")

    if not domain:
        return None

    # 2. Try common career URL patterns
    candidates = [
        f"https://{domain}/careers",
        f"https://{domain}/jobs",
        f"https://{domain}/about/careers",
        f"https://{domain}/company/careers",
        f"https://careers.{domain}",
        f"https://jobs.{domain}",
    ]

    # (pattern, board-root extractor): grab just the slug, not a specific job link
    ats_patterns = [
        (r'https?://(?:boards|job-boards)\.greenhouse\.io/([^/\s"\'<>?#]+)',
         lambda m: f"https://boards.greenhouse.io/{m.group(1)}"),
        (r'https?://jobs\.lever\.co/([^/\s"\'<>?#]+)',
         lambda m: f"https://jobs.lever.co/{m.group(1)}"),
        (r'https?://jobs\.ashbyhq\.com/([^/\s"\'<>?#]+)',
         lambda m: f"https://jobs.ashbyhq.com/{m.group(1)}"),
        (r'https?://([a-z0-9-]+\.wd\d+\.myworkdayjobs\.com)/([^/\s"\'<>?#]+)',
         lambda m: f"https://{m.group(1)}/{m.group(2)}"),
    ]

    for url in candidates:
        try:
            resp = requests.get(
                url,
                headers={'User-Agent': 'Mozilla/5.0'},
                timeout=8,
                allow_redirects=True,
            )
            if resp.status_code != 200:
                continue
            # Check if the page embeds a known ATS — return the board root
            for pattern, to_root in ats_patterns:
                m = re.search(pattern, resp.text, re.I)
                if m:
                    found = to_root(m)
                    logger.info(f"Found ATS board for {company_name}: {found}")
                    return found
            # The career page itself works — use it
            logger.info(f"Found career page for {company_name}: {resp.url}")
            return resp.url
        except Exception:
            continue

    logger.warning(f"Could not find career URL for {company_name} (domain: {domain})")
    return None


HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/120.0.0.0 Safari/537.36'
    )
}

# How long a careers page that showed nothing at first gets to fill in its postings.
SETTLE_SECONDS = 6

# iCIMS career sites (Jibe) ask automated readers to leave this long between requests (robots.txt).
JIBE_SECONDS = 5

# CSS selectors for generic sites — ordered most-specific to least
GENERIC_SELECTORS = [
    '.opening',
    '.job-post',
    '.posting',
    '[class*="ashby-job-posting-brief"]',
    '.job-ad',
    '.job-posting',
    '.job-item',
    '.job-card',
    '[data-job-id]',
    'article.job',
    'div[data-position-id]',
    'tr.job-listing',
]


class JobScraper:
    def __init__(self, rate_limit_seconds: float = 1.5, max_pages: Optional[int] = None,
                 page_timeout_ms: int = 60000, window_days: Optional[int] = None):
        self.rate_limit_seconds = rate_limit_seconds
        # The survey keeps only postings from the last window_days. A Workday board lists
        # newest first, so once a whole page is older than that, the rest is too.
        self.window_days = window_days
        # A Check (a trial scrape George runs to judge a career page) reads only
        # the first pages, and gives a slow page less time.
        self.max_pages = max_pages
        self.page_timeout_ms = page_timeout_ms
        self._playwright = None
        self._browser = None

    def _get_browser(self):
        if self._browser is None:
            self._playwright = sync_playwright().start()
            # The installed Chrome first: Playwright's own browser goes missing
            # whenever the package updates (it had, on the Hub, until 2026-11-10,
            # and every careers-page scrape failed silently).
            try:
                self._browser = self._playwright.chromium.launch(channel='chrome', headless=True)
            except Exception:
                self._browser = self._playwright.chromium.launch(headless=True)
        return self._browser

    def close(self):
        if self._browser:
            self._browser.close()
        if self._playwright:
            self._playwright.stop()
        self._browser = None
        self._playwright = None

    @staticmethod
    def _strip_html(text: str) -> str:
        """Posting HTML to readable text: paragraphs and list items on their own lines.
        Greenhouse sends its HTML escaped (&lt;p&gt;), so unescape it first."""
        if not text:
            return ''
        if '&lt;' in text:
            text = html_lib.unescape(text)
        soup = BeautifulSoup(text, 'html.parser')
        for br in soup.find_all('br'):
            br.replace_with('\n')
        for li in soup.find_all('li'):
            li.insert_before('• ')
        for el in soup.find_all(['p', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol']):
            el.insert_after('\n\n')          # a blank line between paragraphs
        for el in soup.find_all(['li', 'div', 'tr']):
            el.insert_after('\n')
        out = re.sub(r'[ \t\xa0]+', ' ', soup.get_text())
        out = re.sub(r' *\n[ \n]*', lambda m: '\n\n' if m.group(0).count('\n') > 1 else '\n', out)
        return out.strip()

    def detect_platform(self, url: str) -> str:
        if any(x in url for x in ['myworkdayjobs.com', 'myworkdaysite.com', 'workday.com/wday']):
            return 'workday'
        if any(x in url for x in ['greenhouse.io', 'boards.greenhouse.io', 'job-boards.greenhouse.io']):
            return 'greenhouse'
        if any(x in url for x in ['lever.co', 'jobs.lever.co']):
            return 'lever'
        if 'ashbyhq.com' in url:
            return 'ashby'
        if 'smartrecruiters.com' in url:
            return 'smartrecruiters'
        if 'oraclecloud.com' in url and '/sites/' in url:
            return 'oracle'
        if 'careers.hireology.com' in url:
            return 'hireology'
        return 'generic'

    def infer_location_type(self, location: Optional[str]) -> Optional[str]:
        if not location:
            return None
        loc = location.lower()
        if 'remote' in loc:
            return 'remote'
        elif 'hybrid' in loc:
            return 'hybrid'
        return 'on_site'

    def _resolve_url(self, href: str, base_url: str) -> str:
        if href.startswith('http'):
            return href
        return urljoin(base_url, href)

    # ── Workday ──────────────────────────────────────────────────────────────

    def _scrape_workday(self, url: str) -> List[Dict]:
        """Use Workday's internal search API (no Playwright needed)."""
        parsed = urlparse(url)
        tenant, board, prefix = workday_parts(url)

        # Board name is the first path segment; discover it via redirect if absent
        if not board:
            try:
                resp = requests.get(url, headers=HEADERS, timeout=15, allow_redirects=True)
                final_parts = [p for p in urlparse(resp.url).path.strip('/').split('/') if p]
                board = final_parts[0] if final_parts else 'External'
            except Exception as e:
                logger.warning(f"Workday redirect discovery failed for {url}: {e}")
                board = 'External'
            prefix = f"/{board}"

        base = f"https://{parsed.hostname}"
        api_url = f"{base}/wday/cxs/{tenant}/{board}/jobs"
        logger.info(f"Workday API: POST {api_url}")

        jobs: List[Dict] = []
        seen_urls: set = set()
        offset = 0
        limit = 20
        pages = 0

        while True:
            if self.max_pages and pages >= self.max_pages:
                self.truncated = True   # more pages left: what wasn't read isn't closed
                break
            pages += 1
            try:
                time.sleep(self.rate_limit_seconds)
                resp = requests.post(
                    api_url,
                    json={"limit": limit, "offset": offset, "searchText": "",
                          "locations": [], "categories": []},
                    headers={**HEADERS, 'Content-Type': 'application/json'},
                    timeout=30,
                )
                if resp.status_code != 200:
                    logger.warning(f"Workday API {resp.status_code} for {api_url}")
                    break

                data = resp.json()
                postings = data.get('jobPostings', [])
                if not postings:
                    break

                new_on_page = 0
                for p in postings:
                    title = p.get('title', '')
                    location = p.get('locationsText', '')
                    posted_on = p.get('postedOn', '')
                    ext_path = p.get('externalPath', '')
                    # The posting page lives under the board: /{board}/job/…
                    # Without the board the link doesn't open (tested 2026-11-10).
                    job_url = f"{base}{prefix}{ext_path}" if ext_path else ''
                    if title and job_url and job_url not in seen_urls:
                        seen_urls.add(job_url)
                        new_on_page += 1
                        jobs.append({'title': title, 'location': location,
                                     'salary': None, 'url': job_url,
                                     'posted_date': posted_on})

                # Workday can hand back the same page again; stop when a page brings nothing new.
                if len(postings) < limit or new_on_page == 0:
                    break
                # Past the survey's window: every posting on this page is dated, and older.
                # (A posting with no readable date never counts as old.) What wasn't read
                # isn't closed: the 7-day prune retires it instead.
                if self.window_days:
                    cutoff = datetime.utcnow() - timedelta(days=self.window_days)
                    dates = [self.process_posted_date(p.get('postedOn', '')) for p in postings]
                    if dates and all(d is not None and d < cutoff for d in dates):
                        self.truncated = True
                        logger.info(f"Workday: past the {self.window_days}-day window after {pages} pages for {url}")
                        break
                offset += limit

            except Exception as e:
                logger.error(f"Workday API error for {api_url}: {e}")
                break

        logger.info(f"Workday: {len(jobs)} jobs from {url}")
        return jobs

    # ── Greenhouse ───────────────────────────────────────────────────────────

    def _scrape_greenhouse(self, url: str) -> List[Dict]:
        """Use Greenhouse's public boards API."""
        parsed = urlparse(url)
        hostname = parsed.hostname or ''
        path_parts = [p for p in parsed.path.strip('/').split('/') if p]

        if 'greenhouse.io' in hostname:
            slug = path_parts[0] if path_parts else None
        else:
            slug = None

        if not slug:
            logger.warning(f"Could not extract Greenhouse slug from {url}")
            return []

        api_url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
        logger.info(f"Greenhouse API: GET {api_url}")

        try:
            time.sleep(self.rate_limit_seconds)
            resp = requests.get(api_url, headers=HEADERS, timeout=30)
            if resp.status_code != 200:
                logger.warning(f"Greenhouse API {resp.status_code} for {api_url}")
                return []

            jobs: List[Dict] = []
            for job in resp.json().get('jobs', []):
                title = job.get('title', '')
                job_url = job.get('absolute_url', '')
                location = (job.get('location') or {}).get('name', '')
                updated_at = job.get('updated_at', '')
                description = self._strip_html(job.get('content', ''))
                if title and job_url:
                    jobs.append({'title': title, 'location': location,
                                 'salary': None, 'url': job_url,
                                 'posted_date': updated_at,
                                 'description': description})

            logger.info(f"Greenhouse: {len(jobs)} jobs from {url}")
            return jobs

        except Exception as e:
            logger.error(f"Greenhouse API error for {url}: {e}")
            return []

    # ── Lever ────────────────────────────────────────────────────────────────

    def _scrape_lever(self, url: str) -> List[Dict]:
        """Use Lever's public postings API."""
        parsed = urlparse(url)
        path_parts = [p for p in parsed.path.strip('/').split('/') if p]
        company = path_parts[0] if path_parts else None

        if not company:
            logger.warning(f"Could not extract Lever company slug from {url}")
            return []

        api_url = f"https://api.lever.co/v0/postings/{company}?mode=json"
        logger.info(f"Lever API: GET {api_url}")

        try:
            time.sleep(self.rate_limit_seconds)
            resp = requests.get(api_url, headers=HEADERS, timeout=30)
            if resp.status_code != 200:
                logger.warning(f"Lever API {resp.status_code} for {api_url}")
                return []

            jobs: List[Dict] = []
            for p in resp.json():
                title = p.get('text', '')
                job_url = p.get('hostedUrl', '')
                cats = p.get('categories', {})
                location = cats.get('location', '') or ''
                created_ms = p.get('createdAt')
                posted = (datetime.utcfromtimestamp(created_ms / 1000).isoformat()
                          if created_ms else None)
                description = p.get('descriptionPlain', '') or self._strip_html(p.get('description', ''))
                if title and job_url:
                    jobs.append({'title': title, 'location': location,
                                 'salary': None, 'url': job_url,
                                 'posted_date': posted,
                                 'description': description})

            logger.info(f"Lever: {len(jobs)} jobs from {url}")
            return jobs

        except Exception as e:
            logger.error(f"Lever API error for {url}: {e}")
            return []

    # ── Ashby ────────────────────────────────────────────────────────────────

    def _scrape_ashby(self, url: str) -> List[Dict]:
        """Use Ashby's public posting API, fall back to generic scrape."""
        parsed = urlparse(url)
        hostname = parsed.hostname or ''
        path_parts = [p for p in parsed.path.strip('/').split('/') if p]

        if 'jobs.ashbyhq.com' in hostname:
            company = path_parts[0] if path_parts else None
        elif 'ashbyhq.com' in hostname:
            company = hostname.replace('.ashbyhq.com', '')
        else:
            company = None

        if not company:
            return self._scrape_generic(url)

        api_url = f"https://api.ashbyhq.com/posting-api/job-board/{company}"
        logger.info(f"Ashby API: GET {api_url}")

        try:
            time.sleep(self.rate_limit_seconds)
            resp = requests.get(api_url, headers=HEADERS, timeout=30)
            if resp.status_code != 200:
                return self._scrape_generic(url)

            jobs: List[Dict] = []
            for job in resp.json().get('jobs', []):
                title = job.get('title', '')
                job_url = job.get('jobUrl', '')
                location = job.get('location', '')
                published_at = job.get('publishedAt', '')
                if title and job_url:
                    jobs.append({'title': title, 'location': location,
                                 'salary': None, 'url': job_url,
                                 'posted_date': published_at})

            logger.info(f"Ashby: {len(jobs)} jobs from {url}")
            return jobs

        except Exception as e:
            logger.error(f"Ashby API error for {url}: {e}")
            return self._scrape_generic(url)

    # ── SmartRecruiters ──────────────────────────────────────────────────────

    def _scrape_smartrecruiters(self, url: str) -> List[Dict]:
        """Use SmartRecruiters' public postings API with pagination."""
        parsed = urlparse(url)
        hostname = parsed.hostname or ''
        path_parts = [p for p in parsed.path.strip('/').split('/') if p]

        # URL forms: careers.smartrecruiters.com/{slug}
        #            jobs.smartrecruiters.com/{slug}
        #            www.smartrecruiters.com/{slug}
        company = path_parts[0] if 'smartrecruiters.com' in hostname and path_parts else None
        if not company:
            logger.warning(f"Could not extract SmartRecruiters slug from {url}")
            return self._scrape_generic(url)

        api_url = f"https://api.smartrecruiters.com/v1/companies/{company}/postings"
        logger.info(f"SmartRecruiters API: GET {api_url}")

        jobs: List[Dict] = []
        offset = 0
        limit = 100

        while True:
            try:
                time.sleep(self.rate_limit_seconds)
                resp = requests.get(
                    api_url,
                    params={"limit": limit, "offset": offset},
                    headers=HEADERS,
                    timeout=30,
                )
                if resp.status_code != 200:
                    logger.warning(f"SmartRecruiters API {resp.status_code} for {api_url}")
                    break

                data = resp.json()
                postings = data.get('content', [])
                if not postings:
                    break

                for p in postings:
                    title = p.get('name', '')
                    # 'ref' is the API's own address; people open the posting page.
                    job_url = f"https://jobs.smartrecruiters.com/{company}/{p['id']}" if p.get('id') else ''
                    loc_obj = p.get('location') or {}
                    loc_parts = [
                        loc_obj.get('city', ''),
                        loc_obj.get('region', ''),
                        (loc_obj.get('country', '') or '').upper(),
                    ]
                    location = ', '.join(x for x in loc_parts if x) or None
                    if title and job_url:
                        jobs.append({'title': title, 'location': location,
                                     'salary': None, 'url': job_url,
                                     'posted_date': p.get('releasedDate', '')})

                total_found = data.get('totalFound', 0)
                offset += len(postings)
                if offset >= total_found or len(postings) < limit:
                    break

            except Exception as e:
                logger.error(f"SmartRecruiters API error for {api_url}: {e}")
                break

        logger.info(f"SmartRecruiters: {len(jobs)} jobs from {url}")
        return jobs

    # ── Boards read a page at a time, newest first ────────────────────────────

    def _read_pages(self, name: str, url: str, fetch: Callable[[int, int], Tuple[List[Dict], int, int]],
                    wait: Optional[float] = None) -> List[Dict]:
        """fetch(page, postings so far) gives (postings, how many the page held, the board's total).
        Stops at the end, at max_pages, or past the survey's window. Anything short of the
        whole board sets truncated, so what wasn't read isn't closed."""
        jobs: List[Dict] = []
        seen: set = set()
        rows, page = 0, 0
        while True:
            if self.max_pages and page >= self.max_pages:
                self.truncated = True
                break
            try:
                time.sleep(self.rate_limit_seconds if wait is None else wait)
                batch, held, total = fetch(page, rows)
            except Exception as e:
                logger.warning(f"{name}: page {page + 1} failed for {url}: {e}")
                self.truncated = True
                break
            page += 1
            rows += held
            new = [j for j in batch if j['title'] and j['url'] and j['url'] not in seen]
            seen.update(j['url'] for j in new)
            jobs += new
            if rows >= total:
                break
            if not new:
                self.truncated = True   # the board says there are more, but gave none
                break
            if self.window_days:
                cutoff = datetime.utcnow() - timedelta(days=self.window_days)
                dates = [self.process_posted_date(j.get('posted_date')) for j in batch]
                if all(d is not None and d < cutoff for d in dates):
                    self.truncated = True
                    break
        logger.info(f"{name}: {len(jobs)} jobs from {url}")
        return jobs

    def _scrape_oracle(self, url: str) -> List[Dict]:
        """Oracle Recruiting's own search, the one its pages use."""
        host, site, _ = oracle_parts(url)

        def fetch(page, rows):
            found, total = oracle_page(url, 100, rows)
            out = []
            for j in found:
                places = [j.get('PrimaryLocation')] + [x.get('Name') for x in j.get('secondaryLocations') or []]
                location = '; '.join(dict.fromkeys(x for x in places if x))
                kind = j.get('WorkplaceType')
                if kind and kind.lower() in ('remote', 'hybrid'):
                    location = f"{location} ({kind})" if location else kind
                out.append({'title': (j.get('Title') or '').strip(), 'location': location[:250] or None, 'salary': None,
                            'url': f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{j['Id']}" if j.get('Id') else '',
                            'posted_date': j.get('PostedDate')})
            return out, len(found), total
        return self._read_pages('Oracle', url, fetch)

    def _scrape_hireology(self, url: str) -> List[Dict]:
        def fetch(page, rows):
            found, total = hireology_jobs(url)
            out = []
            for j in found:
                places = [', '.join(x for x in (l.get('city'), l.get('state')) if x)
                          for l in j.get('locations') or [] if isinstance(l, dict)]
                places += [k for k, on in (('Remote', j.get('remote')), ('Hybrid', j.get('hybrid'))) if on]
                out.append({'title': (j.get('name') or '').strip(), 'location': '; '.join(x for x in places if x) or None,
                            'salary': None, 'url': j.get('career_site_url') or '', 'posted_date': j.get('created_at'),
                            'description': self._strip_html(j.get('job_description') or '')})
            return out, len(found), total
        return self._read_pages('Hireology', url, fetch)

    def _read_site_software(self, html: str, url: str) -> List[Dict]:
        """Career sites on the company's own address, known by what the page is built with."""
        if 'app.jibecdn.com' in html:
            return self._scrape_jibe(url)
        if 'rmkcdn.successfactors.com' in html:
            return self._scrape_successfactors(url)
        return []

    def _scrape_jibe(self, url: str) -> List[Dict]:
        """iCIMS career sites: the page's own postings list, descriptions included."""
        p = urlparse(url)
        base = f"https://{p.hostname}"
        path = p.path.rstrip('/') if p.path.rstrip('/').endswith('/jobs') else '/jobs'
        picked = {k: v for k, v in parse_qsl(p.query) if k in ('keywords', 'location', 'woe', 'stretch', 'stretchUnit',
                                                               'categories', 'country', 'state', 'city', 'tags2')}

        def fetch(page, rows):
            r = requests.get(f"{base}/api/jobs", headers=HEADERS, timeout=30,
                             params={**picked, 'page': page + 1, 'limit': 100, 'sortBy': 'posted_date',
                                     'descending': 'true', 'internal': 'false'})
            r.raise_for_status()
            d = r.json()
            out = []
            for j in [x.get('data') or {} for x in d.get('jobs') or []]:
                location = j.get('full_location') or j.get('location_name')
                kind = next((k for k in ('Remote', 'Hybrid') for n in range(1, 9)
                             for t in (j.get(f'tags{n}') or []) if str(t).strip().lower() == k.lower()), None)
                if kind and kind.lower() not in (location or '').lower():
                    location = f"{location} ({kind})" if location else kind
                text = '<br><br>'.join(x for x in (j.get('description'), j.get('responsibilities'), j.get('qualifications')) if x)
                out.append({'title': (j.get('title') or '').strip(), 'location': (location or '')[:250] or None, 'salary': None,
                            'url': f"{base}{path}/{j['slug']}" if j.get('slug') else '',
                            'posted_date': (j.get('posted_date') or '')[:19], 'description': self._strip_html(text)})
            return out, len(out), d.get('totalCount') or 0
        return self._read_pages('iCIMS', url, fetch, wait=max(JIBE_SECONDS, self.rate_limit_seconds))

    def _scrape_successfactors(self, url: str) -> List[Dict]:
        """SuccessFactors career sites: the search page's table, newest first, 25 a page.
        Some (EY) leave out the date; their postings count from the day they're first read."""
        p = urlparse(url)
        base = f"https://{p.hostname}"
        brand = re.match(r'(/.*)?/search(?:/|$)', p.path)
        path = f"{(brand.group(1) or '') if brand else ''}/search/"
        picked = {k: v for k, v in parse_qsl(p.query) if k in ('q', 'locationsearch') or k.startswith('optionsFacetsDD_')}

        def fetch(page, rows):
            r = requests.get(f"{base}{path}?" + urlencode({'q': '', **picked, 'sortColumn': 'referencedate',
                                                           'sortDirection': 'desc', 'startrow': rows}),
                             headers=HEADERS, timeout=30)
            r.raise_for_status()
            soup = BeautifulSoup(r.text, 'html.parser')
            label = soup.select_one('.paginationLabel')
            n = re.search(r'of\s+([\d.,]+)', label.get_text(' ', strip=True)) if label else None
            found = soup.select('tr.data-row')
            out = []
            for row in found:
                link, place, day = row.select_one('a.jobTitle-link'), row.select_one('.jobLocation'), row.select_one('.jobDate')
                if not link or not link.get('href'):
                    continue
                if place and place.select_one('.jobLocation'):
                    place = place.select_one('.jobLocation')
                posted = None
                try:
                    posted = datetime.strptime(' '.join(day.get_text().split()), '%b %d, %Y').isoformat() if day else None
                except ValueError:
                    pass
                out.append({'title': link.get_text(' ', strip=True), 'salary': None,
                            'location': ' '.join(place.get_text(' ').split()) or None if place else None,
                            'url': urljoin(base, link['href']), 'posted_date': posted})
            total = int(re.sub(r'\D', '', n.group(1))) if n else len(found) + rows
            return out, len(found), total
        return self._read_pages('SuccessFactors', url, fetch)

    # ── Generic (Playwright) ──────────────────────────────────────────────────

    def _fetch_page_playwright(self, url: str, settle: bool = False) -> Optional[str]:
        """The page's HTML as it arrives; with settle, after up to SETTLE_SECONDS more
        (less once a job board shows up), with what it requested kept in _requested."""
        page = None
        self._requested: List[str] = []
        try:
            time.sleep(self.rate_limit_seconds)
            browser = self._get_browser()
            page = browser.new_page()
            page.set_extra_http_headers({'User-Agent': HEADERS['User-Agent']})
            if settle:
                page.on('request', lambda r: self._requested.append(r.url))
            page.goto(url, wait_until='domcontentloaded', timeout=self.page_timeout_ms)
            for _ in range(SETTLE_SECONDS if settle else 0):
                page.wait_for_timeout(1000)
                if boards_on_page(page.content() + '\n' + '\n'.join(self._requested)):
                    break
            return page.content()
        except PlaywrightTimeoutError:
            logger.warning(f"Page load timeout for {url}")
            return None
        except Exception as e:
            logger.error(f"Failed to fetch {url}: {e}")
            return None
        finally:
            if page:
                try:
                    page.close()
                except Exception:
                    pass

    @staticmethod
    def _clean_title(t: str) -> str:
        """Careers pages often wrap a title with an icon's name and a teaser:
        "iconExecutive Assistant: The D. E. Shaw group seeks ..." → "Executive Assistant"."""
        t = re.sub(r"^\s*icon(?=[A-Z])", "", (t or "").replace("\xa0", " ")).strip()
        if len(t) > 60 and ": " in t:
            t = t.split(": ", 1)[0].strip()
        return t

    def _parse_generic_html(self, html: str, base_url: str) -> List[Dict]:
        soup = BeautifulSoup(html, 'html.parser')

        elements = []
        for selector in GENERIC_SELECTORS:
            elements = soup.select(selector)
            if elements:
                logger.info(f"Matched '{selector}': {len(elements)} elements for {base_url}")
                break

        if not elements:
            logger.warning(f"No job elements found for {base_url}")
            return []

        jobs: List[Dict] = []
        for el in elements:
            try:
                title = location = salary = posted_date = url = None

                for tag in ['h1', 'h2', 'h3', 'h4']:
                    t = el.find(tag)
                    if t and t.get_text(strip=True):
                        title = t.get_text(strip=True)
                        break

                link = el.find('a', href=True)
                if link:
                    url = self._resolve_url(link['href'], base_url)
                    if not title:
                        title = link.get_text(strip=True)

                loc_el = el.find(['span', 'div', 'dd'], class_=lambda c: c and any(
                    x in c.lower() for x in ['location', 'job-location', 'city']
                ))
                if not loc_el:
                    loc_el = el.find(string=lambda s: s and any(
                        x in s.lower() for x in ['remote', 'hybrid']
                    ))
                if loc_el:
                    location = (loc_el.get_text(strip=True)
                                if hasattr(loc_el, 'get_text') else str(loc_el).strip())

                sal_el = el.find(string=lambda s: s and any(
                    x in s for x in ['$', '€', '£', 'salary', 'Salary']
                ))
                if sal_el:
                    salary = sal_el.strip()

                date_el = el.find(string=lambda s: s and any(
                    x in s.lower() for x in ['ago', 'posted', 'days', 'hours', 'weeks']
                ))
                if date_el:
                    posted_date = date_el.strip()

                title = self._clean_title(title) if title else title
                if title and url:
                    jobs.append({'title': title, 'location': location,
                                 'salary': salary, 'url': url,
                                 'posted_date': posted_date})
            except Exception as e:
                logger.error(f"Error parsing element: {e}")

        return jobs

    def _read_boards(self, text: str, base_url: str) -> List[Dict]:
        """The postings of the job board a careers page hands off to: the boards named in
        its HTML (or in what it loads), most-mentioned first, until one answers."""
        boards = boards_on_page(text)
        slug = lambda u: urlparse(u).path.strip('/').split('/')[-1]  # noqa: E731
        boards.sort(key=lambda b: -text.count(slug(b[1])))
        for platform, board in boards[:3]:
            loc = oracle_parts(base_url)[2] if platform == 'oracle' else ''
            if loc:
                board += f"/jobs?locationId={loc}"   # the place picked on the company's own page
            jobs = self.scrape_career_page(board)
            if jobs:
                logger.info(f"Read the {platform} board {board} (from {base_url})")
                return jobs
        return []

    def _scrape_generic(self, url: str) -> List[Dict]:
        html = self._fetch_page_playwright(url)
        if not html:
            return []
        jobs = self._read_site_software(html, url) or self._parse_generic_html(html, url) or self._read_boards(html, url)
        if jobs:
            return jobs

        # Nothing in the page as it arrived: many fill in their postings afterwards. Look
        # again once it has loaded, at what it shows and at what it asked for.
        html = self._fetch_page_playwright(url, settle=True)
        if not html:
            return []
        jobs = self._read_boards(html + "\n" + "\n".join(self._requested), url)
        if jobs:
            return jobs
        jobs = self._parse_generic_html(html, url)
        if jobs:
            self.truncated = True   # often only the first page of a longer list: what's missing isn't closed
        return jobs

    # ── Dispatch ─────────────────────────────────────────────────────────────

    def scrape_career_page(self, url: str) -> List[Dict]:
        self.truncated = False
        platform = self.detect_platform(url)
        logger.info(f"Scraping {url} (platform: {platform})")

        if platform == 'workday':
            return self._scrape_workday(url)
        elif platform == 'greenhouse':
            return self._scrape_greenhouse(url)
        elif platform == 'lever':
            return self._scrape_lever(url)
        elif platform == 'ashby':
            return self._scrape_ashby(url)
        elif platform == 'smartrecruiters':
            return self._scrape_smartrecruiters(url)
        elif platform == 'oracle':
            return self._scrape_oracle(url)
        elif platform == 'hireology':
            return self._scrape_hireology(url)
        else:
            return self._scrape_generic(url)

    # ── Date parsing ─────────────────────────────────────────────────────────

    def process_posted_date(self, date_str: Optional[str]) -> Optional[datetime]:
        if not date_str:
            return None
        s = date_str.strip()

        # ISO 8601: Greenhouse ("2024-01-15T12:00:00.000Z"), Lever, Ashby
        try:
            return datetime.fromisoformat(s.replace('Z', '+00:00')).replace(tzinfo=None)
        except ValueError:
            pass

        s_lower = s.lower()

        # Workday "Posted Today" / "Posted 30+ Days Ago" / "Posted 2 Days Ago"
        if 'today' in s_lower:
            return datetime.utcnow()

        match = re.search(r'(\d+)\+?\s*(hour|day|week|month)', s_lower)
        if match:
            n = int(match.group(1))
            unit = match.group(2)
            if unit == 'hour':
                return datetime.utcnow() - timedelta(hours=n)
            if unit == 'day':
                return datetime.utcnow() - timedelta(days=n)
            if unit == 'week':
                return datetime.utcnow() - timedelta(weeks=n)
            if unit == 'month':
                return datetime.utcnow() - timedelta(days=n * 30)

        return None
