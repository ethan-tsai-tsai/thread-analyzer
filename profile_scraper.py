"""
Threads Profile Scraper
=======================
Scrapes a public profile's own posts with engagement metrics, so you can see
which of YOUR topics/angles actually landed.

Profile posts live in the SSR blob under `data.mediaData.edges[].node...`, but
only the first ~4 are server-rendered; the rest paginate via GraphQL on scroll.
So this both reads the SSR batch AND intercepts GraphQL responses while scrolling.
The post substructure is identical to search, so it reuses search_scraper's parser.

Usage:
    python profile_scraper.py rationalcoord [--output profile_posts.csv] [--max-scrolls 20]
    python profile_scraper.py https://www.threads.com/@rationalcoord
"""

import argparse
import json
import logging
import random
import re
import sys

import pandas as pd
from playwright.sync_api import sync_playwright

from search_scraper import POST_FIELDS, USER_AGENT, extract_posts

logger = logging.getLogger(__name__)

_HANDLE_RE = re.compile(r"@([A-Za-z0-9._]+)")


def _normalize_handle(raw: str) -> str:
    """Accept 'rationalcoord', '@rationalcoord', or a full profile URL."""
    raw = raw.strip()
    m = _HANDLE_RE.search(raw)
    handle = m.group(1) if m else raw.lstrip("@")
    return handle.rstrip("/")


def scrape_profile(
    handle: str,
    output_path: str | None = "profile_posts.csv",
    max_scrolls: int = 20,
    headless: bool = True,
) -> pd.DataFrame:
    """Scrape a profile's own posts with engagement, sorted by total_engagement (desc)."""
    handle = _normalize_handle(handle)
    if not handle:
        raise ValueError("handle must be a non-empty username or profile URL")

    url = f"https://www.threads.com/@{handle}"
    all_posts: list[dict] = []
    seen: set[str] = set()

    def _add(post: dict) -> bool:
        key = post["url"] or f"{post['username']}:{post['text'][:60]}"
        if key in seen:
            return False
        seen.add(key)
        all_posts.append(post)
        return True

    def _keep_own(posts: list[dict]) -> None:
        """Only keep posts authored by this handle (profile feeds can include reposts)."""
        for p in posts:
            if p["username"].lower() == handle.lower() and _add(p):
                logger.info("  [+] (%d) %s...", p["total_engagement"], p["text"][:50])

    def _on_response(response):
        try:
            if "graphql" not in response.url:
                return
            if "application/json" not in response.headers.get("content-type", ""):
                return
            body = response.json()
        except Exception:
            return
        _keep_own(extract_posts(body, handle))

    def _harvest_ssr(page):
        for script in page.query_selector_all("script[type='application/json']"):
            raw = script.inner_text() or ""
            if "thread_items" not in raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            _keep_own(extract_posts(data, handle))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ],
        )
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1440, "height": 900},
            locale="en-US",
            timezone_id="America/Los_Angeles",
        )
        context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )
        page = context.new_page()
        page.on("response", _on_response)

        logger.info("[*] Profile: %s", url)
        page.goto(url, wait_until="networkidle", timeout=60_000)
        page.wait_for_timeout(2500)

        _harvest_ssr(page)
        logger.info("[*] After SSR: %d posts", len(all_posts))

        prev = len(all_posts)
        idle = 0
        for i in range(max_scrolls):
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(random.uniform(1.5, 3.5) * 1000)
            _harvest_ssr(page)
            logger.info("  [scroll %d/%d] posts: %d", i + 1, max_scrolls, len(all_posts))
            if len(all_posts) == prev:
                idle += 1
                if idle >= 3:
                    logger.info("[*] No new posts after 3 scrolls. Stopping.")
                    break
            else:
                idle = 0
            prev = len(all_posts)

        browser.close()

    if not all_posts:
        logger.warning(
            "[!] No posts captured for @%s. The profile may be private/empty, "
            "or Meta changed its structure. Re-run probe_profile.py to inspect.",
            handle,
        )
        df = pd.DataFrame(columns=POST_FIELDS)
    else:
        df = (
            pd.DataFrame(all_posts, columns=POST_FIELDS)
            .sort_values("total_engagement", ascending=False)
            .reset_index(drop=True)
        )

    if output_path:
        df.to_csv(output_path, index=False, encoding="utf-8-sig")
        logger.info("[*] Done! %d posts saved to %s", len(df), output_path)
    return df


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    parser = argparse.ArgumentParser(description="Scrape a Threads profile's own posts.")
    parser.add_argument("handle", help="Username, @handle, or full profile URL")
    parser.add_argument("--output", "-o", default="profile_posts.csv")
    parser.add_argument("--max-scrolls", type=int, default=20)
    parser.add_argument("--no-headless", action="store_true")
    args = parser.parse_args()

    df = scrape_profile(
        handle=args.handle,
        output_path=args.output,
        max_scrolls=args.max_scrolls,
        headless=not args.no_headless,
    )
    if not df.empty:
        print(f"\n{len(df)} posts, ranked by engagement:\n", file=sys.stderr)
        for _, r in df.head(15).iterrows():
            print(f"  {r['total_engagement']:>6}  {r['text'][:70]}", file=sys.stderr)


if __name__ == "__main__":
    main()
