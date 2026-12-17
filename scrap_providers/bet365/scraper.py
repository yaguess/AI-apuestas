"""One-shot, read-only Playwright capture of Bet365's public homepage."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from ..models import Quote
from .errors import Bet365Error
from .parser import parse_homepage_markets
from .pipeline import parse_and_store
from .storage import save_raw_html

DEFAULT_URL = "https://www.bet365.es/#/HO/"
TAB_SELECTOR = "div.hcm-a nav button.rct-351fa8"
EXCLUDED_TABS = {"Casino", "Directo"}
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class Bet365ScrapeError(Bet365Error):
    """A live capture failed or returned no trustworthy quotes."""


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
                const nav = document.querySelector('div.hcm-a nav');
                const button = [...nav.querySelectorAll('button.rct-351fa8')]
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
                    const nav = document.querySelector('div.hcm-a nav');
                    const selected = nav?.querySelector('button[aria-selected="true"] span');
                    return selected?.textContent?.trim() === name
                        && document.querySelector('[data-spotlight-pod] h2');
                }""",
                arg=tab_name,
                timeout=timeout_ms,
            )
        except PlaywrightTimeoutError as exc:
            raise Bet365ScrapeError(f"Timed out loading homepage tab: {tab_name}") from exc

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
            const nav = document.querySelector('div.hcm-a nav');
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

    for tab_name, url in routes:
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
                continue

            # Some accessible full-sport pages use sections directly, outside
            # spotlight pods. Wrap the main content so the shared parser sees
            # the normal section markup.
            wrapped = page.evaluate(
                """name => {
                    const main = document.querySelector('main');
                    if (!main) return null;
                    const html = main.innerHTML;
                    if (!html.includes('cpr-07')) return null;
                    return '<div data-spotlight-pod="" data-bet365-sport-tab="' +
                        name.replaceAll('"', '&quot;') + '"><h2>' +
                        name.replaceAll('<', '&lt;').replaceAll('>', '&gt;') +
                        '</h2>' + html + '</div>';
                }""",
                tab_name,
            )
            if wrapped:
                captured_pods.append(wrapped)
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
    output_format: str = "jsonl",
    headless: bool = True,
    timeout_ms: int = 45_000,
    url: str = DEFAULT_URL,
    all_tabs: bool = True,
    all_sections: bool = True,
) -> tuple[list[Quote], Path, Path]:
    """Capture homepage 1X2 and two-way result markets across public sport sections."""
    captured_at = datetime.now(timezone.utc)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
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
                page.locator("[data-spotlight-pod] div.cpr-07").first.wait_for(
                    state="visible", timeout=timeout_ms
                )
                # Wait for the three prices in the first card, not for network idle:
                # live pages maintain connections and may never become network-idle.
                page.locator("[data-spotlight-pod] div.cpr-07 span[data-content]").first.wait_for(
                    state="visible", timeout=timeout_ms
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
                    "Timed out waiting for public homepage odds. No retry was attempted. "
                    f"Page excerpt: {body[:300]!r}"
                ) from exc
            final_url = page.url
        finally:
            browser.close()

    raw_path = save_raw_html(data_dir, html, captured_at)
    quotes, quotes_path = parse_and_store(
        html,
        parser=parse_homepage_markets,
        data_dir=data_dir,
        output_format=output_format,
        source_url=final_url,
        captured_at=captured_at,
        raw_file=raw_path.as_posix(),
        error_hint=f"Raw HTML retained at {raw_path}",
    )
    return quotes, raw_path, quotes_path
