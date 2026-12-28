"""One-shot, read-only Playwright capture of Bet365's public homepage."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from ...common_functions.browser import IMAGE_FREE_ARGUMENTS
from .errors import Bet365Error
from .storage import save_raw_html

# What: Bet365 public homepage URL.
# Use case: Default navigation target for live captures.
# Format: Absolute HTTPS URL.
DEFAULT_URL = "https://www.bet365.es/#/HO/"

# What: CSS selector for homepage sport-tab navigation buttons.
# Use case: Live capture discovers tabs and their names from the rendered page.
# Business rule: Bet365 regenerates its class names, so only element names and
# attributes are used. The first matching bar is the sport bar.
# Format: Playwright selector for tab button elements.
TAB_SELECTOR = "nav:has(button[aria-selected]) >> nth=0 >> button[aria-selected]"

# What: CSS selector for an event row of the selected tab.
# Business rule: Rows show their footer even while prices are suspended, so
# readiness never depends on one tab having open prices.
# Format: CSS selector.
EVENT_ROW_SELECTOR = "[data-spotlight-pod] section footer"

# What: Longest wait for the event rows of one tab.
# Business rule: Some tabs have no events, so the capture moves on after this.
# Units: Milliseconds.
TAB_ROWS_TIMEOUT_MS = 5_000

# What: Consecutive empty sport pages after which the capture stops asking.
# Business rule: Bet365 can withhold these pages; repeating the request is not
# acceptable, and the homepage tabs are kept either way.
# Units: Count of pages.
MAX_EMPTY_ROUTES = 3

# What: Homepage tabs excluded from sports capture.
# Business rule: Casino and in-play/direct pages are not public sports result tabs.
# Format: Set of exact, case-sensitive Spanish tab labels.
EXCLUDED_TABS = {"Casino", "Directo"}

# What: Browser user-agent string for live captures.
# Use case: Chromium presents a desktop Chrome identity to the public Bet365 page.
# Format: Mozilla-compatible HTTP User-Agent string.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# What: Default live-capture timeout.
# Business rule: Navigation and DOM waits allow a public page enough time to render.
# Units: Milliseconds.
DEFAULT_TIMEOUT_MS = 45_000


class Bet365ScrapeError(Bet365Error):
    """A live capture failed or returned no trustworthy quotes."""


def _wait_for_event_rows(page: Page) -> None:
    """
    Give the selected tab time to render its events.

    Parameters
    ----------
    page : Page
        Homepage with a sport tab selected.

    Note
    ----
    A tab without events is valid, so running out of time is not an error.
    """
    try:
        page.locator(EVENT_ROW_SELECTOR).first.wait_for(
            state="attached", timeout=TAB_ROWS_TIMEOUT_MS
        )
    except PlaywrightTimeoutError:
        pass


def _capture_sport_tabs(page: Page, timeout_ms: int) -> str:
    """Visit each homepage sport tab once and combine its rendered pod."""
    tab_names: list[str] = page.locator(TAB_SELECTOR).evaluate_all(
        """buttons => [...new Set(buttons
            .map(button => button.querySelector('span')?.textContent?.trim())
            .filter(Boolean))]"""
    )
    tab_names = [name for name in tab_names if name not in EXCLUDED_TABS]
    if not tab_names:
        raise Bet365ScrapeError("No homepage sport tabs were found")

    captured_pods: list[str] = []
    for tab_name in tab_names:
        clicked = page.evaluate(
            """name => {
                const nav = document.querySelector('nav:has(button[aria-selected])');
                const button = [...(nav?.querySelectorAll('button[aria-selected]') ?? [])]
                    .find(el => el.querySelector('span')?.textContent?.trim() === name);
                if (!button) return false;
                button.click();
                return true;
            }""",
            tab_name,
        )
        if not clicked:
            raise Bet365ScrapeError(f"Homepage sport tab disappeared: {tab_name}")
        try:
            page.wait_for_function(
                """name => {
                    const nav = document.querySelector('nav:has(button[aria-selected])');
                    const selected = nav?.querySelector('button[aria-selected="true"] span');
                    return selected?.textContent?.trim() === name
                        && document.querySelector('[data-spotlight-pod] h2');
                }""",
                arg=tab_name,
                timeout=timeout_ms,
            )
        except PlaywrightTimeoutError as exc:
            raise Bet365ScrapeError(f"Timed out loading homepage tab: {tab_name}") from exc
        _wait_for_event_rows(page)

        pod_html = page.locator("[data-spotlight-pod]").first.evaluate(
            """(pod, name) => {
                pod.setAttribute('data-bet365-sport-tab', name);
                return pod.outerHTML;
            }""",
            tab_name,
        )
        captured_pods.append(pod_html)

    return _wrap_pods(captured_pods)


def _wrap_pods(pods: list[str]) -> str:
    return (
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        "<title>Bet365 homepage sport tabs</title></head><body>"
        + "\n".join(pods)
        + "</body></html>"
    )


def _capture_current_tab(page: Page) -> str:
    """Capture only the currently selected homepage tab."""
    pod_html = page.locator("[data-spotlight-pod]").first.evaluate(
        """pod => {
            const nav = document.querySelector('nav:has(button[aria-selected])');
            const name = nav?.querySelector('button[aria-selected="true"] span')?.textContent?.trim();
            if (name) pod.setAttribute('data-bet365-sport-tab', name);
            return pod.outerHTML;
        }"""
    )
    return _wrap_pods([pod_html])


def _discover_sport_routes(page: Page) -> list[tuple[str, str]]:
    """Discover public A-Z sport routes from Bet365's homepage header API."""
    routes = page.evaluate(
        """async () => {
            const u = 'https://www.bet365.es/homepagecontentapi/header?lid=3&zid=0&pd=%23HO%23&cid=171&cstid=1&tcstid=1&crid=17&cgid=4&ctid=171';
            const r = await fetch(u, { credentials: 'include' });
            const text = await r.text();
            const skipped = new Set(['Casino', 'Resultados', 'Próximo', 'Place Holder 1', 'Place Holder 2', 'Place Holder 3', 'Place Holder 4']);
            const found = [];
            const seen = new Set();
            const re = /MA;NA=([^;]+);CL=(\d+);PD=([^;]+);/g;
            let m;
            while ((m = re.exec(text)) !== null) {
                const name = m[1].trim();
                const pd = m[3].trim();
                if (!name || skipped.has(name) || !pd.startsWith('#')) continue;
                if (seen.has(name)) continue;
                seen.add(name);
                const parts = pd.replace(/^#/, '').replace(/#$/, '').split('#');
                found.push({ name, url: 'https://www.bet365.es/#/' + parts.join('/') + '/' });
            }
            return found;
        }"""
    )
    return [(item["name"], item["url"]) for item in routes]


def _capture_sport_routes(page: Page, timeout_ms: int) -> str:
    """Visit all discovered public sport routes and combine their DOM pods."""
    routes = _discover_sport_routes(page)
    captured_pods: list[str] = []
    empty_routes = 0

    for tab_name, url in routes:
        if empty_routes == MAX_EMPTY_ROUTES:
            print(
                f"WARNING: Bet365 served {MAX_EMPTY_ROUTES} sport pages in a row without "
                "events; keeping the homepage tabs only from here.",
                file=sys.stderr,
            )
            break
        empty_routes += 1
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if response is not None and response.status >= 400:
                continue
            page.wait_for_timeout(800)

            pod_count = page.locator("[data-spotlight-pod]").count()
            if pod_count:
                pods = page.locator("[data-spotlight-pod]").evaluate_all(
                    """(nodes, name) => nodes.map(pod => {
                        pod.setAttribute('data-bet365-sport-tab', name);
                        return pod.outerHTML;
                    })""",
                    tab_name,
                )
                captured_pods.extend(pods)
                empty_routes = 0
                continue

            # Some accessible full-sport pages use sections directly, outside
            # spotlight pods. Wrap those sections so the shared parser sees
            # the normal section markup.
            wrapped = page.evaluate(
                """name => {
                    const html = [...document.querySelectorAll('section')]
                        .filter(section => section.querySelector('footer'))
                        .map(section => section.outerHTML).join('');
                    if (!html) return null;
                    return '<div data-spotlight-pod="" data-bet365-sport-tab="' +
                        name.replaceAll('"', '&quot;') + '"><h2>' +
                        name.replaceAll('<', '&lt;').replaceAll('>', '&gt;') +
                        '</h2>' + html + '</div>';
                }""",
                tab_name,
            )
            if wrapped:
                captured_pods.append(wrapped)
                empty_routes = 0
        except Exception:
            # A route can be unavailable, time out, or redirect. Continue with
            # the remaining public sports rather than retrying or bypassing it.
            continue

    return _wrap_pods(captured_pods)


def _capture_all_sections(page: Page, timeout_ms: int) -> str:
    """Capture homepage highlights plus every discoverable public sport route."""
    highlighted = _capture_sport_tabs(page, timeout_ms)
    try:
        sections = _capture_sport_routes(page, timeout_ms)
    except Exception:
        return highlighted

    # Merge highlighted pods and route pods without relying on duplicate CSS.
    return highlighted.replace("</body></html>", "") + sections.replace(
        "<!doctype html><html lang=\"es\"><head><meta charset=\"utf-8\"><title>"
        "Bet365 homepage sport tabs</title></head><body>",
        "",
    )


def scrape_bet365(
    *,
    data_dir: Path,
    headless: bool = True,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    url: str = DEFAULT_URL,
    all_tabs: bool = True,
    all_sections: bool = True,
) -> tuple[Path, str]:
    """
    Capture public Bet365 sport sections and save the raw HTML.

    Parameters
    ----------
    data_dir : Path
        Root directory for raw captures.
    headless : bool
        Whether Chromium runs without a visible window.
    timeout_ms : int
        Maximum wait in milliseconds for navigation and DOM operations.
    url : str
        Bet365 page URL to open.
    all_tabs : bool
        Whether to capture every highlighted homepage sport tab.
    all_sections : bool
        Whether to include discoverable public sport routes.

    Returns
    -------
    tuple[Path, str]
        Saved raw HTML path and the final URL reached after redirects.

    Raises
    ------
    Bet365ScrapeError
        If the live capture cannot produce trustworthy HTML.

    Note
    ----
    The capture stops at the raw HTML checkpoint. Parsing and storage are a
    later step that reads the returned file.
    """
    captured_at = datetime.now(timezone.utc)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless, args=IMAGE_FREE_ARGUMENTS)
        try:
            context = browser.new_context(
                locale="es-ES",
                timezone_id="Europe/Madrid",
                user_agent=USER_AGENT,
                viewport={"width": 1440, "height": 1200},
            )
            page = context.new_page()
            page.set_default_timeout(timeout_ms)
            try:
                response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                if response is not None and response.status >= 400:
                    raise Bet365ScrapeError(f"Bet365 returned HTTP {response.status}")
                # Wait for the first event, not for network idle: live pages
                # maintain connections and may never become network-idle.
                page.locator(EVENT_ROW_SELECTOR).first.wait_for(
                    state="attached", timeout=timeout_ms
                )
                html = (
                    _capture_all_sections(page, timeout_ms)
                    if all_sections
                    else _capture_sport_tabs(page, timeout_ms)
                    if all_tabs
                    else _capture_current_tab(page)
                )
            except PlaywrightTimeoutError as exc:
                body = page.locator("body").inner_text(timeout=5_000)
                raise Bet365ScrapeError(
                    "Timed out waiting for public homepage events. No retry was attempted. "
                    f"Page excerpt: {body[:300]!r}"
                ) from exc
            final_url = page.url
        finally:
            browser.close()

    raw_path = save_raw_html(data_dir, html, captured_at)
    return raw_path, final_url
