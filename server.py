"""
Threads Replies MCP Server
===========================
A local MCP server that can scrape a Threads post URL, store the replies,
and provide search/analysis tools — all via MCP tools.

Run: python server.py
"""

import asyncio
import logging
from pathlib import Path

import pandas as pd
from mcp.server.fastmcp import FastMCP

from scraper import scrape_thread_replies
from search_scraper import scrape_search
from profile_scraper import scrape_profile

logger = logging.getLogger(__name__)

mcp = FastMCP("ThreadsDatabase")

CSV_PATH = Path(__file__).parent / "replies.csv"
SEARCH_CSV = Path(__file__).parent / "search_results.csv"
PROFILE_CSV = Path(__file__).parent / "profile_posts.csv"


def _load_replies() -> pd.DataFrame:
    """Load and clean the replies CSV."""
    if not CSV_PATH.exists():
        raise FileNotFoundError(
            "No replies data yet. Use the scrape_thread tool first with a Threads post URL."
        )
    df = pd.read_csv(CSV_PATH)
    df = df.dropna(subset=["text"])
    df = df[df["text"].str.strip() != ""]
    return df.reset_index(drop=True)


def _format_replies(df: pd.DataFrame) -> str:
    """Format a DataFrame of replies into a readable string."""
    if df.empty:
        return "No replies found."
    lines = []
    for _, row in df.iterrows():
        ts = f" ({row['timestamp']})" if pd.notna(row.get("timestamp")) else ""
        lines.append(f"@{row['username']}{ts}: {row['text']}")
    return "\n".join(lines)


@mcp.tool()
async def scrape_thread(url: str, max_scrolls: int = 20) -> str:
    """Scrape replies from a public Threads post URL.

    Opens a browser, navigates to the post, intercepts GraphQL API responses
    to extract replies, and saves them locally. This must be called before
    using get_all_replies or search_replies.

    Args:
        url: Full URL of the Threads post (e.g. https://www.threads.com/@user/post/ABC123)
        max_scrolls: Maximum scroll iterations for loading more replies (default: 20)
    """
    try:
        df = await asyncio.to_thread(
            scrape_thread_replies,
            url=url,
            output_path=str(CSV_PATH),
            max_scrolls=max_scrolls,
            headless=True,
        )
        if df.empty:
            return (
                "Scraping completed but no replies were captured. "
                "The post may have no replies, or Meta may have blocked the request. "
                "Try again or use a different post URL."
            )
        return (
            f"Successfully scraped {len(df)} replies from:\n{url}\n\n"
            f"You can now use get_all_replies() or search_replies(keyword) to analyze them.\n\n"
            f"Preview (first 5):\n{_format_replies(df.head(5))}"
        )
    except ValueError as exc:
        return f"Invalid URL: {exc}"
    except Exception as exc:
        return f"Scraping failed: {exc}"


@mcp.tool()
def get_all_replies() -> str:
    """Get all scraped Threads replies.

    Returns a formatted list of all replies with username, timestamp and text.
    Call scrape_thread first if no data exists yet.
    """
    try:
        df = _load_replies()
        return f"Total replies: {len(df)}\n\n{_format_replies(df)}"
    except FileNotFoundError as exc:
        return str(exc)
    except Exception as exc:
        return f"Error reading replies: {exc}"


@mcp.tool()
def search_replies(keyword: str) -> str:
    """Search Threads replies for a keyword (case-insensitive).

    Args:
        keyword: The search term to filter replies by.

    Returns matching replies with username and text.
    """
    try:
        df = _load_replies()
        mask = df["text"].str.contains(keyword, case=False, na=False)
        matches = df[mask]
        return (
            f"Found {len(matches)} replies matching '{keyword}':\n\n"
            f"{_format_replies(matches)}"
        )
    except FileNotFoundError as exc:
        return str(exc)
    except Exception as exc:
        return f"Error searching replies: {exc}"


@mcp.tool()
def get_reply_stats() -> str:
    """Get statistics about the scraped replies.

    Returns reply count, unique users, most active commenters,
    and time range of replies.
    """
    try:
        df = _load_replies()
        total = len(df)
        unique_users = df["username"].nunique()

        # Most active commenters
        top_users = df["username"].value_counts().head(10)
        top_users_str = "\n".join(
            f"  @{user}: {count} replies" for user, count in top_users.items()
        )

        # Time range
        ts_col = pd.to_datetime(df["timestamp"], errors="coerce")
        valid_ts = ts_col.dropna()
        if not valid_ts.empty:
            time_range = f"{valid_ts.min().isoformat()} to {valid_ts.max().isoformat()}"
        else:
            time_range = "No timestamp data available"

        # Average reply length
        avg_len = df["text"].str.len().mean()

        return (
            f"Reply Statistics:\n"
            f"  Total replies: {total}\n"
            f"  Unique users: {unique_users}\n"
            f"  Avg reply length: {avg_len:.0f} characters\n"
            f"  Time range: {time_range}\n\n"
            f"Top commenters:\n{top_users_str}"
        )
    except FileNotFoundError as exc:
        return str(exc)
    except Exception as exc:
        return f"Error computing stats: {exc}"


# ---------------------------------------------------------------------------
# Topic / search analysis tools
# ---------------------------------------------------------------------------
def _format_top_posts(df: pd.DataFrame, n: int = 15) -> str:
    """Format ranked search posts into a readable leaderboard."""
    if df.empty:
        return "No posts found."
    lines = []
    for _, r in df.head(n).iterrows():
        snippet = (r["text"] or "").replace("\n", " ")[:90]
        lines.append(
            f"  [{int(r['total_engagement']):>6}] @{r['username']}  "
            f"(♥{int(r['like_count'])} 💬{int(r['reply_count'])} "
            f"🔁{int(r['repost_count'])} ❝{int(r['quote_count'])})\n"
            f"          {snippet}\n          {r['url']}"
        )
    return "\n".join(lines)


def _topic_stats(df: pd.DataFrame) -> str:
    """Summary stats for a topic's captured posts."""
    if df.empty:
        return "no data"
    eng = df["total_engagement"]
    return (
        f"posts={len(df)} | total_engagement={int(eng.sum())} | "
        f"avg={eng.mean():.0f} | median={eng.median():.0f} | max={int(eng.max())}"
    )


@mcp.tool()
async def search_topic(keyword: str, max_results: int = 15, max_scrolls: int = 6) -> str:
    """Scrape public Threads SEARCH results for a keyword, ranked by engagement.

    Captures post-level metrics (likes, replies, reposts, quotes) so you can see
    which angles/hooks on a topic actually get traffic. Runs logged-out, so it
    returns the top relevance-ranked results (~15-20 posts per keyword).

    Args:
        keyword: The topic / keyword to search (e.g. "vibe coding", "AI agent").
        max_results: How many top posts to return (default 15).
        max_scrolls: Scroll attempts to load more results (default 6).
    """
    try:
        df = await asyncio.to_thread(
            scrape_search,
            keyword=keyword,
            output_path=str(SEARCH_CSV),
            max_scrolls=max_scrolls,
            headless=True,
        )
        if df.empty:
            return (
                f"No results captured for '{keyword}'. Meta may have blocked the "
                "request or changed its page structure. Try again or a different keyword."
            )
        return (
            f"Top posts for '{keyword}' (ranked by engagement):\n"
            f"Stats: {_topic_stats(df)}\n\n"
            f"{_format_top_posts(df, max_results)}"
        )
    except ValueError as exc:
        return f"Invalid keyword: {exc}"
    except Exception as exc:
        return f"Search failed: {exc}"


@mcp.tool()
async def compare_topics(keywords: list[str], max_scrolls: int = 4) -> str:
    """Compare several topics by their search engagement to see which gets traffic.

    Scrapes each keyword's top search results and reports per-topic engagement
    stats side by side, sorted by average engagement. Use this to decide which
    topic angle to write about next.

    Args:
        keywords: List of topics to compare (e.g. ["vibe coding", "AI agent", "LangGraph"]).
        max_scrolls: Scroll attempts per keyword (default 4, lower = faster).
    """
    if not keywords:
        return "Provide at least one keyword to compare."
    rows = []
    for kw in keywords:
        try:
            df = await asyncio.to_thread(
                scrape_search, keyword=kw, output_path=None,
                max_scrolls=max_scrolls, headless=True,
            )
        except Exception as exc:
            rows.append((kw, None, f"failed: {exc}"))
            continue
        if df.empty:
            rows.append((kw, 0, "no results"))
        else:
            rows.append((kw, df["total_engagement"].mean(), _topic_stats(df)))

    rows.sort(key=lambda r: (r[1] is None, -(r[1] or 0)))
    out = ["Topic comparison (sorted by avg engagement):\n"]
    for kw, avg, detail in rows:
        avg_str = f"{avg:.0f}" if isinstance(avg, (int, float)) else "—"
        out.append(f"  avg {avg_str:>7}  | '{kw}'  ({detail})")
    return "\n".join(out)


@mcp.tool()
def get_topic_results(top_n: int = 20) -> str:
    """Re-read the last search_topic results without re-scraping.

    Args:
        top_n: Number of top posts to return (default 20).
    """
    try:
        if not SEARCH_CSV.exists():
            return "No search results yet. Use search_topic(keyword) first."
        df = pd.read_csv(SEARCH_CSV)
        if df.empty:
            return "Last search returned no results."
        df = df.sort_values("total_engagement", ascending=False).reset_index(drop=True)
        kw = df["keyword"].iloc[0] if "keyword" in df.columns else "?"
        return (
            f"Last search '{kw}' — {_topic_stats(df)}\n\n"
            f"{_format_top_posts(df, top_n)}"
        )
    except Exception as exc:
        return f"Error reading search results: {exc}"


# ---------------------------------------------------------------------------
# Own-profile analysis tools
# ---------------------------------------------------------------------------
@mcp.tool()
async def scrape_profile_posts(handle: str, max_scrolls: int = 20) -> str:
    """Scrape your own (or any public) Threads profile's posts with engagement.

    Returns your posts ranked by total engagement so you can see which of your
    topics/angles actually landed. Runs logged-out and paginates by scrolling.

    Args:
        handle: Username, @handle, or full profile URL (e.g. "rationalcoord"
                or "https://www.threads.com/@rationalcoord").
        max_scrolls: Scroll attempts to load older posts (default 20).
    """
    try:
        df = await asyncio.to_thread(
            scrape_profile,
            handle=handle,
            output_path=str(PROFILE_CSV),
            max_scrolls=max_scrolls,
            headless=True,
        )
        if df.empty:
            return (
                f"No posts captured for '{handle}'. The profile may be private/empty, "
                "or Meta may have blocked the request. Try again."
            )
        return (
            f"@{df['keyword'].iloc[0]} — {len(df)} posts captured.\n"
            f"Stats: {_topic_stats(df)}\n\n"
            f"Your posts ranked by engagement:\n{_format_top_posts(df, len(df))}"
        )
    except ValueError as exc:
        return f"Invalid handle: {exc}"
    except Exception as exc:
        return f"Profile scrape failed: {exc}"


@mcp.tool()
def get_my_posts(top_n: int = 30) -> str:
    """Re-read the last scraped profile posts without re-scraping.

    Args:
        top_n: Number of posts to return, ranked by engagement (default 30).
    """
    try:
        if not PROFILE_CSV.exists():
            return "No profile data yet. Use scrape_profile_posts(handle) first."
        df = pd.read_csv(PROFILE_CSV)
        if df.empty:
            return "Last profile scrape returned no posts."
        df = df.sort_values("total_engagement", ascending=False).reset_index(drop=True)
        handle = df["keyword"].iloc[0] if "keyword" in df.columns else "?"
        return (
            f"@{handle} — {_topic_stats(df)}\n\n{_format_top_posts(df, top_n)}"
        )
    except Exception as exc:
        return f"Error reading profile posts: {exc}"


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    mcp.run(transport="stdio")
