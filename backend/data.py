"""
Data layer: prices from CoinGecko, headlines from crypto RSS feeds.

Then the brief assembler — the core teaching moment for multi-source
prompt composition. Read the docstring on `build_brief()` carefully.

──────────────────────────────────────────────────────────────────────
TEACHING: Multi-source prompt composition
──────────────────────────────────────────────────────────────────────
In projects #4–#8, Claude received one data source per call:
  #4: a batch of RSS headlines → sentiment labels
  #6: a price snapshot → one paragraph of commentary
  #8: one receipt image → structured extraction

Here we join TWO sources into a single prompt before calling Claude.
The shape of that joined document — how sections are labeled, ordered,
and formatted — directly determines what Claude can write about.

If you dump prices as a Python list, Claude produces a table.
If you format them as "BTC dropped 3.1% to $65,400", Claude writes prose.
If you include a section header like "=== NARRATIVE CONTEXT ===", Claude
treats it as a writing brief, not raw data.

The key insight: you are not just passing data, you are writing a
*document* that Claude will use as its only source of truth. The quality
of the brief bounds the quality of the commentary.
──────────────────────────────────────────────────────────────────────
"""

import time
from datetime import datetime, timezone, timedelta

import feedparser
import requests
import truststore
truststore.inject_into_ssl()

# ── CoinGecko ─────────────────────────────────────────────────────────────────

COINGECKO_URL = "https://api.coingecko.com/api/v3/coins/markets"
COIN_IDS = [
    "bitcoin", "ethereum", "solana", "ripple",
    "binancecoin", "dogecoin", "cardano",
]

def fetch_prices() -> list[dict]:
    """Fetch live prices for COIN_IDS from CoinGecko.

    Returns a list of normalised coin dicts:
      id, symbol, name, price, change_pct, change_usd, high_24h, low_24h, market_cap

    Raises RuntimeError on any fetch or validation failure — callers turn
    this into an HTTP 503 so the frontend can show a clean error.
    """
    params = {
        "vs_currency":            "usd",
        "ids":                    ",".join(COIN_IDS),
        "order":                  "market_cap_desc",
        "price_change_percentage": "24h",
    }
    try:
        resp = requests.get(COINGECKO_URL, params=params, timeout=10)
        resp.raise_for_status()
    except requests.exceptions.Timeout:
        raise RuntimeError("CoinGecko timed out.")
    except requests.exceptions.HTTPError as e:
        raise RuntimeError(f"CoinGecko HTTP {e.response.status_code}.")
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"CoinGecko request failed: {e}")

    raw = resp.json()
    if not isinstance(raw, list) or len(raw) == 0:
        raise RuntimeError("CoinGecko returned unexpected shape.")

    return [_normalise_coin(c) for c in raw]


def _normalise_coin(c: dict) -> dict:
    return {
        "id":         c["id"],
        "symbol":     c.get("symbol", "").upper(),
        "name":       c.get("name", ""),
        "price":      c.get("current_price"),
        "change_pct": round(c.get("price_change_percentage_24h") or 0, 2),
        "change_usd": round(c.get("price_change_24h") or 0, 2),
        "high_24h":   c.get("high_24h"),
        "low_24h":    c.get("low_24h"),
        "market_cap": c.get("market_cap"),
    }


def top_movers(coins: list[dict], n: int = 3) -> tuple[list[dict], list[dict]]:
    """Return (top_n_gainers, top_n_losers) sorted by 24h % change."""
    sorted_coins = sorted(coins, key=lambda c: c["change_pct"], reverse=True)
    return sorted_coins[:n], sorted_coins[-n:][::-1]


# ── RSS headline fetcher ───────────────────────────────────────────────────────

# feedparser: a library that parses RSS and Atom feed formats into Python
# dicts. RSS is the XML-based syndication format used by most news sites.
# feedparser handles encoding quirks, malformed XML, and varied date formats.

FEEDS = [
    {"name": "CoinDesk",       "url": "https://www.coindesk.com/arc/outboundfeeds/rss/"},
    {"name": "Cointelegraph",  "url": "https://cointelegraph.com/rss"},
    {"name": "Decrypt",        "url": "https://decrypt.co/feed"},
]

HEADLINE_WINDOW_HOURS = 6   # only include articles published in the last N hours
MAX_HEADLINES         = 12  # cap total headlines sent to Claude


def fetch_headlines() -> list[dict]:
    """Pull recent crypto headlines from all configured RSS feeds.

    Strategy:
      - Parse each feed independently; failures are logged and skipped.
      - Filter to articles published within HEADLINE_WINDOW_HOURS.
      - Deduplicate by normalised title (handles reposts across feeds).
      - Sort newest-first and cap at MAX_HEADLINES.

    Returns list of {"title", "source", "published", "summary", "link"}.
    An empty list is a valid return — commentary can still be generated
    from price data alone.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=HEADLINE_WINDOW_HOURS)
    seen_titles: set[str] = set()
    articles: list[dict] = []

    for feed_cfg in FEEDS:
        try:
            parsed = feedparser.parse(feed_cfg["url"])
        except Exception:
            continue  # network failure — skip this source silently

        for entry in parsed.entries:
            title = (entry.get("title") or "").strip()
            if not title:
                continue

            # Deduplicate by normalised (lowercase, stripped) title
            norm = title.lower()
            if norm in seen_titles:
                continue
            seen_titles.add(norm)

            # Parse publication time; skip if we can't parse it or it's too old
            pub = _parse_feed_date(entry)
            if pub is None or pub < cutoff:
                continue

            summary = (entry.get("summary") or entry.get("description") or "").strip()
            # Strip HTML tags from summary if present
            import re
            summary = re.sub(r"<[^>]+>", "", summary)[:300]

            articles.append({
                "title":     title,
                "source":    feed_cfg["name"],
                "published": pub.isoformat(),
                "summary":   summary,
                "link":      entry.get("link", ""),
            })

    # Sort newest-first, cap total
    articles.sort(key=lambda a: a["published"], reverse=True)
    return articles[:MAX_HEADLINES]


def _parse_feed_date(entry) -> datetime | None:
    """Extract publication datetime from a feedparser entry, always UTC."""
    # feedparser normalises dates into time.struct_time via published_parsed
    t = entry.get("published_parsed") or entry.get("updated_parsed")
    if t is None:
        return None
    try:
        # time.struct_time from feedparser is always UTC
        return datetime(*t[:6], tzinfo=timezone.utc)
    except Exception:
        return None


# ── Brief assembler ───────────────────────────────────────────────────────────

def build_brief(coins: list[dict], headlines: list[dict]) -> str:
    """Assemble the structured briefing document sent to Claude.

    ──────────────────────────────────────────────────────────────────
    Why the *shape* of this string matters:
    ──────────────────────────────────────────────────────────────────
    This function is not just formatting — it is writing a document
    that defines what Claude can say. A few specific choices:

    1. SECTION HEADERS IN ALL-CAPS with === borders
       Claude reads these as document structure, not data. It knows
       the PRICES section is the quantitative base and the HEADLINES
       section is the qualitative context. The separation lets it
       synthesise across both rather than treating them as one blob.

    2. Prices written as prose-ready strings, not raw numbers
       "$65,400.00 (+3.1% / +$1,980 24h)" gives Claude a pre-formatted
       figure it can embed directly. Raw floats require Claude to decide
       formatting mid-generation, which produces inconsistency.

    3. Headlines include source + recency signal
       "CoinDesk · 2h ago — {title}" tells Claude:
         (a) how credible the source is (source name matters for tone)
         (b) how fresh the news is (2h ago vs 5h ago changes how Claude
             frames "breaking" vs "overnight" developments)

    4. Explicit task framing at the end
       The final "=== TASK ===" section acts as a writing brief.
       Without it, Claude might summarise the data. With it, Claude
       treats the preceding sections as research and generates prose.
    ──────────────────────────────────────────────────────────────────
    """
    now_utc = datetime.now(timezone.utc)
    ts      = now_utc.strftime("%Y-%m-%d %H:%M UTC")

    # ── Prices section ────────────────────────────────────────────────────────
    price_lines = []
    for c in coins:
        sign   = "+" if c["change_pct"] >= 0 else ""
        dollar = "+" if c["change_usd"] >= 0 else ""
        price_lines.append(
            f"  {c['symbol']:<5} ${c['price']:>12,.2f}   "
            f"{sign}{c['change_pct']:.2f}% / {dollar}${abs(c['change_usd']):,.2f} 24h   "
            f"[H: ${c['high_24h']:,.2f} | L: ${c['low_24h']:,.2f}]"
        )

    # ── Headlines section ─────────────────────────────────────────────────────
    headline_lines = []
    for art in headlines:
        pub    = datetime.fromisoformat(art["published"])
        age_h  = (now_utc - pub).total_seconds() / 3600
        age_str = f"{age_h:.0f}h ago" if age_h >= 1 else f"{int(age_h*60)}m ago"
        headline_lines.append(
            f"  [{art['source']} · {age_str}] {art['title']}"
        )
        if art.get("summary"):
            headline_lines.append(f"    → {art['summary'][:200]}")

    if not headline_lines:
        headline_lines = ["  No headlines available within the last 6 hours."]

    brief = f"""=== CRYPTO MARKET BRIEF — {ts} ===

=== LIVE PRICES (24-hour window) ===
{chr(10).join(price_lines)}

=== RECENT CRYPTO HEADLINES (last {HEADLINE_WINDOW_HOURS}h) ===
{chr(10).join(headline_lines)}

=== TASK ===
Write a sell-side analyst morning commentary based on the data above.
Use specific coin names, exact prices, and exact percentage moves.
Connect the price action to the headlines where a link is plausible.
Do not reference data you were not given. Do not pad with generic market observations.
"""
    return brief
