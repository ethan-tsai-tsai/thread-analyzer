"""
Threads Search / Topic Scraper
==============================
Scrapes the public Threads SEARCH results for a keyword and captures
POST-LEVEL engagement metrics (likes, replies, reposts, quotes, reshares)
so you can rank what topics/angles get traffic.

Why this is separate from scraper.py:
  - Reply scraping reads `thread_items` from intercepted GraphQL responses.
  - Search results are server-side rendered into a <script type="application/json">
    blob under  data.searchResults.edges[].node.thread.thread_items[].post
    and do NOT arrive through the reply GraphQL path. Different source,
    different parser.

Usage:
    python search_scraper.py "vibe coding" [--output search_results.csv] [--max-scrolls 8]
"""

import argparse
import json
import logging
import random
import sys
from datetime import datetime, timezone
from urllib.parse import quote

import pandas as pd
from playwright.sync_api import sync_playwright

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

POST_FIELDS = [
    "username", "text",
    "like_count", "reply_count", "repost_count", "quote_count", "reshare_count",
    "total_engagement", "url", "timestamp", "keyword",
]
_MAX_WALK_DEPTH = 30


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------
def _parse_post_node(post: dict, keyword: str) -> dict | None:
    """Pull username, text, and engagement counts from a search post node."""
    if not isinstance(post, dict):
        return None

    user = post.get("user") or {}
    username = user.get("username", "") or ""

    caption = post.get("caption") or {}
    text = (caption.get("text") or "").strip()

    code = post.get("code", "") or ""
    like_count = int(post.get("like_count") or 0)

    tpa = post.get("text_post_app_info") or {}
    reply_count = int(tpa.get("direct_reply_count") or 0)
    repost_count = int(tpa.get("repost_count") or 0)
    quote_count = int(tpa.get("quote_count") or 0)
    reshare_count = int(tpa.get("reshare_count") or 0)

    taken_at = post.get("taken_at") or 0
    timestamp = (
        datetime.fromtimestamp(taken_at, tz=timezone.utc).isoformat()
        if taken_at else ""
    )

    if not username and not text:
        return None

    url = f"https://www.threads.com/@{username}/post/{code}" if username and code else ""
    total = like_count + reply_count + repost_count + quote_count + reshare_count

    return {
        "username": username,
        "text": text,
        "like_count": like_count,
        "reply_count": reply_count,
        "repost_count": repost_count,
        "quote_count": quote_count,
        "reshare_count": reshare_count,
        "total_engagement": total,
        "url": url,
        "timestamp": timestamp,
        "keyword": keyword,
    }


def extract_posts(obj, source: str) -> list[dict]:
    """Walk a parsed JSON blob and pull the primary post of each result.

    Generic over the container: matches any `edges[].node.thread.thread_items[0].post`,
    so it handles search (`searchResults.edges`), profile (`mediaData.edges`), and
    GraphQL pagination responses with the same shape. `_parse_post_node` returning
    None filters out non-post edges, so over-matching is harmless.

    `source` is stored on each row (the search keyword or the profile handle).
    """
    posts: list[dict] = []

    def _walk(node, depth=0):
        if depth > _MAX_WALK_DEPTH:
            return
        if isinstance(node, dict):
            edges = node.get("edges")
            if isinstance(edges, list):
                for edge in edges:
                    inner = ((edge or {}).get("node") or {})
                    # search nests under node.thread.thread_items;
                    # profile feeds put thread_items directly under node.
                    thread = inner.get("thread") if isinstance(inner.get("thread"), dict) else {}
                    items = inner.get("thread_items") or thread.get("thread_items") or []
                    if isinstance(items, list) and items:
                        parsed = _parse_post_node((items[0] or {}).get("post"), source)
                        if parsed:
                            posts.append(parsed)
            for value in node.values():
                _walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                _walk(value, depth + 1)

    _walk(obj)
    return posts


# Backward-compatible alias (search keeps calling the old name).
def extract_search_posts(obj, keyword: str) -> list[dict]:
    return extract_posts(obj, keyword)


# ---------------------------------------------------------------------------
# Scraper
# ---------------------------------------------------------------------------
def scrape_search(
    keyword: str,
    output_path: str | None = "search_results.csv",
    max_scrolls: int = 8,
    headless: bool = True,
) -> pd.DataFrame:
    """Scrape ranked search results for a keyword with engagement metrics.

    Strategy:
      1. Extract the SSR `<script type="application/json">` blob (top results).
      2. Also intercept GraphQL responses in case scrolling paginates.
      3. Re-read SSR scripts after each scroll to catch React-injected batches.
    Returns a DataFrame sorted by total_engagement (desc).
    """
    if not keyword or not keyword.strip():
        raise ValueError("keyword must be a non-empty string")

    url = f"https://www.threads.com/search?q={quote(keyword)}&serp_type=default"
    all_posts: list[dict] = []
    seen: set[str] = set()

    def _add(post: dict) -> bool:
        key = post["url"] or f"{post['username']}:{post['text'][:60]}"
        if key in seen:
            return False
        seen.add(key)
        all_posts.append(post)
        return True

    def _on_response(response):
        try:
            if "graphql" not in response.url:
                return
            if "application/json" not in response.headers.get("content-type", ""):
                return
            body = response.json()
        except Exception:
            return
        for post in extract_search_posts(body, keyword):
            _add(post)

    def _harvest_ssr(page):
        scripts = page.query_selector_all("script[type='application/json']")
        for script in scripts:
            raw = script.inner_text() or ""
            if "searchResults" not in raw:
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            for post in extract_search_posts(data, keyword):
                if _add(post):
                    logger.info("  [+] @%s (%d): %s...",
                                post["username"], post["total_engagement"], post["text"][:50])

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

        logger.info("[*] Searching: %s", url)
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
                    logger.info("[*] No new results after 3 scrolls. Stopping.")
                    break
            else:
                idle = 0
            prev = len(all_posts)

        browser.close()

    if not all_posts:
        logger.warning(
            "[!] No search results captured. Meta may have changed the SSR schema, "
            "blocked the request, or this keyword has no results. "
            "Re-run probe_search.py to inspect."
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


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    parser = argparse.ArgumentParser(description="Scrape ranked Threads search results.")
    parser.add_argument("keyword", help="Search keyword / topic")
    parser.add_argument("--output", "-o", default="search_results.csv")
    parser.add_argument("--max-scrolls", type=int, default=8)
    parser.add_argument("--no-headless", action="store_true", help="Show the browser window")
    args = parser.parse_args()

    df = scrape_search(
        keyword=args.keyword,
        output_path=args.output,
        max_scrolls=args.max_scrolls,
        headless=not args.no_headless,
    )
    if not df.empty:
        top = df.head(10)
        print(f"\nTop {len(top)} posts for '{args.keyword}' by engagement:\n", file=sys.stderr)
        for _, r in top.iterrows():
            print(f"  {r['total_engagement']:>6}  @{r['username']}: {r['text'][:70]}", file=sys.stderr)


if __name__ == "__main__":
    main()
