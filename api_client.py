"""
api_client.py
-------------
Handles all communication with the Polymarket Data API.
Responsible for:
  - Fetching the top 100 traders by 30-day PnL
  - Fetching open positions for each trader
  - Fetching recent trade activity for each trader
  - Rate limiting to stay under 150 requests / 10 seconds

Polymarket public API docs: https://docs.polymarket.com/#data-api
"""

import time
import logging
import requests
from typing import Optional

# ---------------------------------------------------------------------------
# Logging setup – all modules share the root logger configured in app.py,
# but we create a module-level logger so messages are clearly attributed.
# ---------------------------------------------------------------------------
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Base URLs
# ---------------------------------------------------------------------------
# The Data API (analytics / leaderboard / positions) lives on a separate host
# from the CLOB (order-book) API.
DATA_API_BASE  = "https://data-api.polymarket.com/v1"
GAMMA_API_BASE = "https://gamma-api.polymarket.com"   # market metadata

# ---------------------------------------------------------------------------
# Rate-limit constants
# Polymarket enforces ~150 req / 10 s per IP.  We use a conservative budget.
# ---------------------------------------------------------------------------
_REQUEST_WINDOW_SECONDS = 10          # sliding window length
_MAX_REQUESTS_PER_WINDOW = 140        # stay 10 below the hard cap
_MIN_SLEEP_BETWEEN_CALLS = 0.07       # ~14 req/s steady state (~140/10 s)

# ---------------------------------------------------------------------------
# Simple token-bucket / sliding-window rate limiter
# ---------------------------------------------------------------------------
_request_timestamps: list[float] = []   # stores epoch times of recent calls


def _rate_limited_get(url: str, params: Optional[dict] = None, retries: int = 3) -> dict:
    """
    Wraps requests.get with:
      1. Sliding-window rate limiting  – enforces ≤ _MAX_REQUESTS_PER_WINDOW
         calls in any _REQUEST_WINDOW_SECONDS period.
      2. Automatic retry with exponential back-off on transient HTTP errors.

    Args:
        url     : Full endpoint URL.
        params  : Optional query-string parameters.
        retries : Number of attempts before giving up.

    Returns:
        Parsed JSON response as a Python dict (or list wrapped in dict).
        Returns an empty dict on unrecoverable failure so callers can
        gracefully handle missing data.
    """
    global _request_timestamps

    # --- 1. Enforce rate limit ---
    now = time.time()
    # Remove timestamps outside the current window
    _request_timestamps = [t for t in _request_timestamps if now - t < _REQUEST_WINDOW_SECONDS]

    if len(_request_timestamps) >= _MAX_REQUESTS_PER_WINDOW:
        # Calculate how long we must wait for the oldest request to leave the window
        oldest = _request_timestamps[0]
        sleep_for = _REQUEST_WINDOW_SECONDS - (now - oldest) + 0.05   # small buffer
        logger.debug("Rate limit: sleeping %.2f s", sleep_for)
        time.sleep(max(sleep_for, 0))

    # Small constant pause to smooth request cadence even when under budget
    time.sleep(_MIN_SLEEP_BETWEEN_CALLS)

    # --- 2. Make the request with retry logic ---
    for attempt in range(1, retries + 1):
        try:
            _request_timestamps.append(time.time())
            response = requests.get(url, params=params, timeout=15)
            response.raise_for_status()
            return response.json()

        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else "N/A"
            logger.warning("HTTP %s on %s (attempt %d/%d)", status, url, attempt, retries)
            if status == 429:
                # Respect Retry-After header if present, otherwise back off hard
                retry_after = int(e.response.headers.get("Retry-After", 15))
                logger.warning("Rate-limited by server; sleeping %d s", retry_after)
                time.sleep(retry_after)
            elif attempt < retries:
                time.sleep(2 ** attempt)   # exponential back-off: 2 s, 4 s …

        except requests.exceptions.RequestException as e:
            logger.warning("Request error on %s (attempt %d/%d): %s", url, attempt, retries, e)
            if attempt < retries:
                time.sleep(2 ** attempt)

    logger.error("All %d attempts failed for %s", retries, url)
    return {}


# ===========================================================================
# Public API functions
# ===========================================================================

def fetch_top_traders(limit: int = 100) -> list[dict]:
    """
    Fetch the top traders ranked by 30-day PnL from the Polymarket leaderboard.

    Args:
        limit: How many traders to return (default 100).

    Returns:
        List of trader dicts, each containing at minimum:
            {
              "address": "0x...",
              "pnl":     <float>,     # 30-day profit/loss in USD
              ...
            }
        Returns an empty list on failure.
    """
    logger.info("Fetching top %d traders by 30-day PnL …", limit)

    url    = f"{DATA_API_BASE}/leaderboard"
    params = {
        "window": "1m",    # 30-day / 1-month window
        "limit":  limit,
        "offset": 0,
    }

    raw = _rate_limited_get(url, params=params)

    # The API returns either a list directly or {"data": [...]}
    traders = raw if isinstance(raw, list) else raw.get("data", [])

    logger.info("Retrieved %d traders", len(traders))
    return traders


def fetch_trader_positions(address: str) -> list[dict]:
    """
    Fetch the current open positions for a single trader.

    Args:
        address: The trader's Ethereum wallet address (0x…).

    Returns:
        List of position dicts, each containing at minimum:
            {
              "asset":          "<conditionId or tokenId>",
              "market":         "<questionId>",
              "size":           <float>,     # number of shares held
              "avgPrice":       <float>,     # average entry price (0–1)
              "currentValue":   <float>,     # USD value at current price
              "totalValue":     <float>,     # total portfolio USD value
              "marketQuestion": "<str>",
              "outcome":        "<YES|NO>",
            }
    """
    url = f"{DATA_API_BASE}/positions"
    params = {
        "user":       address,
        "sizeThreshold": 0,   # include all positions, even tiny ones
        "limit":      500,
    }

    raw = _rate_limited_get(url, params=params)
    positions = raw if isinstance(raw, list) else raw.get("data", [])
    return positions


def fetch_trader_activity(address: str, limit: int = 50) -> list[dict]:
    """
    Fetch the most recent trade activity (buys/sells) for a single trader.

    Args:
        address : The trader's Ethereum wallet address.
        limit   : Maximum number of recent trades to retrieve.

    Returns:
        List of trade dicts, each containing at minimum:
            {
              "asset":       "<tokenId>",
              "market":      "<questionId>",
              "side":        "<BUY|SELL>",
              "price":       <float>,       # execution price (0–1)
              "size":        <float>,       # shares traded
              "timestamp":   <int>,         # Unix epoch (seconds)
            }
    """
    url    = f"{DATA_API_BASE}/activity"
    params = {
        "user":  address,
        "limit": limit,
    }

    raw = _rate_limited_get(url, params=params)
    trades = raw if isinstance(raw, list) else raw.get("data", [])
    return trades


def fetch_market_price(condition_id: str) -> Optional[float]:
    """
    Fetch the current best-ask (mid-market) price for a YES token.

    Uses the Gamma API which exposes aggregated market data.

    Args:
        condition_id: The Polymarket conditionId / questionId.

    Returns:
        Current price as a float in [0, 1], or None on failure.
    """
    url    = f"{GAMMA_API_BASE}/markets/{condition_id}"
    raw    = _rate_limited_get(url)
    if not raw:
        return None

    # Gamma API typically returns {"outcomePrices": ["0.72", "0.28"], ...}
    prices = raw.get("outcomePrices")
    if prices and len(prices) > 0:
        try:
            return float(prices[0])   # index 0 == YES price
        except (ValueError, TypeError):
            pass
    return None


def fetch_all_trader_data(top_n: int = 100) -> tuple[list[dict], dict[str, list], dict[str, list]]:
    """
    Convenience function that orchestrates the full data-collection pipeline:
      1. Fetch top N traders.
      2. For each trader: fetch their positions AND recent activity.

    Rate limiting is handled internally by _rate_limited_get so callers
    don't need to worry about it.

    Args:
        top_n: Number of top traders to process.

    Returns:
        Tuple of (traders, positions_by_address, activity_by_address)
            traders                : list of trader dicts from the leaderboard
            positions_by_address   : {address: [position, …]}
            activity_by_address    : {address: [trade, …]}
    """
    traders = fetch_top_traders(limit=top_n)
    positions_by_address: dict[str, list] = {}
    activity_by_address:  dict[str, list] = {}

    total = len(traders)
    for idx, trader in enumerate(traders, start=1):
        address = trader.get("address") or trader.get("proxyWallet", "")
        if not address:
            logger.warning("Trader at index %d has no address, skipping", idx)
            continue

        logger.info("[%d/%d] Fetching data for %s …", idx, total, address[:10])

        positions_by_address[address] = fetch_trader_positions(address)
        activity_by_address[address]  = fetch_trader_activity(address)

    return traders, positions_by_address, activity_by_address
