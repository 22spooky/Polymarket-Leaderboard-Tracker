"""
notifier.py
-----------
Sends Discord webhook alerts when a market meets the high-conviction
entry criteria defined in analyzer.py.

Trigger: Confidence Score > 70  AND  Delta-to-Entry < 5 %

The payload uses Discord's Embed format so alerts are visually rich:
  • Title linked to the Polymarket market page
  • Colour-coded by status
  • Fields for each key metric
  • Timestamp footer

Usage:
    from notifier import send_alert, send_batch_alerts
"""

import logging
import time
from datetime import datetime, timezone
from typing import Optional

import requests

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Polymarket market URL template
# ---------------------------------------------------------------------------
POLYMARKET_MARKET_URL = "https://polymarket.com/event/{market_id}"

# ---------------------------------------------------------------------------
# Discord embed colours (decimal, not hex)
# ---------------------------------------------------------------------------
COLOR_GREEN  = 0x2ECC71   # Early / good entry
COLOR_YELLOW = 0xF1C40F   # Crowded
COLOR_RED    = 0xE74C3C   # Exit Liquidity
COLOR_BLUE   = 0x3498DB   # Generic / Watching
COLOR_PURPLE = 0x9B59B6   # Alert (high-confidence)

# ---------------------------------------------------------------------------
# Throttle: avoid hammering Discord if many alerts fire at once
# ---------------------------------------------------------------------------
_ALERT_COOLDOWN_SECONDS = 1.2   # Discord rate limit: ~1 webhook msg / s


def _status_color(status: str) -> int:
    """Map a status string to a Discord embed colour integer."""
    return {
        "Early":         COLOR_GREEN,
        "Crowded":       COLOR_YELLOW,
        "Exit Liquidity": COLOR_RED,
        "Watching":      COLOR_BLUE,
    }.get(status, COLOR_PURPLE)


def _build_embed(
    market_name:    str,
    market_id:      str,
    current_price:  Optional[float],
    consensus_pct:  float,
    holders:        int,
    confidence:     float,
    delta_pct:      Optional[float],
    vwap:           Optional[float],
    concentration:  float,
    status:         str,
) -> dict:
    """
    Construct a Discord embed dict for one market alert.

    Args: (all sourced from the scored DataFrame row)
        market_name   : Human-readable market question.
        market_id     : Polymarket condition/question ID (for URL).
        current_price : Current YES price (0–1 float).
        consensus_pct : Percentage of top-100 cohort holding.
        holders       : Raw count of cohort holders.
        confidence    : Composite confidence score (0–100).
        delta_pct     : % difference between current price and VWAP entry.
        vwap          : Volume-weighted average entry price.
        concentration : Average portfolio concentration %.
        status        : "Early" | "Crowded" | "Exit Liquidity" | "Watching"

    Returns:
        Dict conforming to the Discord Embed Object spec.
    """
    market_url = POLYMARKET_MARKET_URL.format(market_id=market_id)

    # Format optional floats safely
    price_str   = f"${current_price:.3f}" if current_price is not None else "N/A"
    vwap_str    = f"${vwap:.3f}"          if vwap is not None           else "N/A"
    delta_str   = f"{delta_pct:+.1f}%"   if delta_pct is not None      else "N/A"

    # Status emoji prefix
    emoji_map = {
        "Early":          "🟢",
        "Crowded":        "🟡",
        "Exit Liquidity": "🔴",
        "Watching":       "🔵",
    }
    emoji = emoji_map.get(status, "⚪")

    embed = {
        "title":       f"{emoji} {market_name[:200]}",    # Discord title cap: 256 chars
        "url":         market_url,
        "color":       _status_color(status),
        "description": (
            f"**High-conviction entry signal detected.**\n"
            f"Confidence: **{confidence:.1f}/100** · Status: **{status}**"
        ),
        "fields": [
            {
                "name":   "📊 Current Price",
                "value":  price_str,
                "inline": True,
            },
            {
                "name":   "📈 Avg Entry (VWAP)",
                "value":  vwap_str,
                "inline": True,
            },
            {
                "name":   "Δ to Entry",
                "value":  delta_str,
                "inline": True,
            },
            {
                "name":   "👥 Consensus",
                "value":  f"{holders}/100 traders ({consensus_pct:.0f}%)",
                "inline": True,
            },
            {
                "name":   "💼 Avg Concentration",
                "value":  f"{concentration:.1f}%",
                "inline": True,
            },
            {
                "name":   "🔗 Market Link",
                "value":  f"[View on Polymarket]({market_url})",
                "inline": False,
            },
        ],
        "footer": {
            "text": "Polymarket Tracker · No financial advice"
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    return embed


def send_alert(
    webhook_url:   str,
    market_name:   str,
    market_id:     str,
    current_price: Optional[float],
    consensus_pct: float,
    holders:       int,
    confidence:    float,
    delta_pct:     Optional[float]    = None,
    vwap:          Optional[float]    = None,
    concentration: float              = 0.0,
    status:        str                = "Watching",
    username:      str                = "Polymarket Tracker",
    avatar_url:    Optional[str]      = None,
) -> bool:
    """
    Send a single Discord webhook alert for one market.

    Args:
        webhook_url   : Full Discord webhook URL (from .env / secrets).
        market_name   : Human-readable market title.
        market_id     : Polymarket conditionId used to build the market URL.
        current_price : Current YES price.
        consensus_pct : % of top-100 cohort holding this market.
        holders       : Raw count of holders.
        confidence    : Confidence score (0–100).
        delta_pct     : Delta-to-entry percentage (optional).
        vwap          : VWAP entry price (optional).
        concentration : Average portfolio concentration % (optional).
        status        : Market status label.
        username      : Bot display name in Discord.
        avatar_url    : Optional bot avatar image URL.

    Returns:
        True on success, False on failure.
    """
    if not webhook_url:
        logger.error("No webhook URL provided; cannot send alert.")
        return False

    embed = _build_embed(
        market_name   = market_name,
        market_id     = market_id,
        current_price = current_price,
        consensus_pct = consensus_pct,
        holders       = holders,
        confidence    = confidence,
        delta_pct     = delta_pct,
        vwap          = vwap,
        concentration = concentration,
        status        = status,
    )

    payload: dict = {
        "username":   username,
        "embeds":     [embed],
    }
    if avatar_url:
        payload["avatar_url"] = avatar_url

    try:
        response = requests.post(
            webhook_url,
            json    = payload,
            timeout = 10,
        )

        # Discord returns 204 No Content on success
        if response.status_code in (200, 204):
            logger.info("Alert sent for market: %s", market_name[:60])
            return True
        else:
            logger.warning(
                "Discord webhook returned %d: %s",
                response.status_code,
                response.text[:200],
            )
            return False

    except requests.exceptions.RequestException as e:
        logger.error("Failed to send Discord alert: %s", e)
        return False


def send_batch_alerts(
    webhook_url:    str,
    alert_df,                   # pd.DataFrame – filtered alert candidates
    already_alerted: set[str],  # set of market_ids already notified this run
) -> set[str]:
    """
    Iterate over all rows in an alert DataFrame and send a webhook for each
    market that has not already been alerted in this session.

    Args:
        webhook_url     : Discord webhook URL.
        alert_df        : DataFrame from analyzer.filter_alert_candidates().
        already_alerted : Set of market_ids notified in previous cycles.
                          Prevents flooding the channel with duplicates.

    Returns:
        Updated already_alerted set (pass back in on the next refresh cycle).
    """
    if alert_df.empty:
        logger.info("No alert candidates this cycle.")
        return already_alerted

    newly_alerted: set[str] = set()

    for _, row in alert_df.iterrows():
        market_id = row.get("market_id", "")
        if market_id in already_alerted:
            logger.debug("Skipping already-alerted market: %s", market_id[:20])
            continue

        success = send_alert(
            webhook_url   = webhook_url,
            market_name   = str(row.get("market_question", "Unknown market")),
            market_id     = market_id,
            current_price = row.get("current_price"),
            consensus_pct = float(row.get("consensus_pct", 0)),
            holders       = int(row.get("holders", 0)),
            confidence    = float(row.get("confidence_score", 0)),
            delta_pct     = row.get("delta_to_entry_pct"),
            vwap          = row.get("vwap_entry"),
            concentration = float(row.get("avg_concentration_pct", 0)),
            status        = str(row.get("status", "Watching")),
        )

        if success:
            newly_alerted.add(market_id)

        # Respect Discord's ~1 msg/s rate limit
        time.sleep(_ALERT_COOLDOWN_SECONDS)

    already_alerted |= newly_alerted
    logger.info("Sent %d new alerts this cycle.", len(newly_alerted))
    return already_alerted


def send_summary_alert(webhook_url: str, total_markets: int, alert_count: int, refresh_ts: str) -> None:
    """
    Optional: Send a short summary heartbeat message to Discord so you can
    confirm the tracker is alive without spamming per-market embeds.

    Args:
        webhook_url   : Discord webhook URL.
        total_markets : Total markets tracked this refresh cycle.
        alert_count   : Number of alert-threshold markets found.
        refresh_ts    : Human-readable timestamp string of last refresh.
    """
    if not webhook_url:
        return

    payload = {
        "username": "Polymarket Tracker",
        "embeds": [{
            "title":       "📡 Tracker Heartbeat",
            "color":       COLOR_BLUE,
            "description": (
                f"**Last refresh:** {refresh_ts}\n"
                f"Markets tracked: **{total_markets}**\n"
                f"High-conviction alerts: **{alert_count}**"
            ),
            "footer":    {"text": "Polymarket Tracker · No financial advice"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }]
    }

    try:
        requests.post(webhook_url, json=payload, timeout=10)
    except Exception as e:
        logger.warning("Heartbeat send failed: %s", e)
