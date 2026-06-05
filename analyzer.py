"""
analyzer.py
-----------
Processes raw Polymarket data and produces a scored, enriched DataFrame
ready for display in the Streamlit dashboard and Discord alerts.

Scoring model
─────────────
Confidence Score (0–100) is a weighted composite of three sub-scores:

  1. Consensus   (40 pts max)
     What fraction of the top-100 wallet cohort holds this market?
     A higher fraction → more social proof among elite traders.

  2. Recency     (35 pts max)
     Time-decayed signal based on when the most recent relevant trade
     occurred.  Uses an exponential decay with a 24-hour half-life so
     a trade from 6 h ago scores nearly full marks while one from 3 days
     ago contributes very little.

  3. Concentration (25 pts max)
     Average position size as a fraction of each holder's total portfolio.
     High concentration = traders are "putting their money where their mouth
     is"; low concentration = noise / diversification filler.

Delta-to-Entry
──────────────
  (current_price − VWAP) / VWAP  × 100  expressed as a percentage.
  Negative values mean the market is currently cheaper than where the
  smart-money entered → potential early-entry opportunity.

Status logic
────────────
  "Early"         current price ≤ VWAP × 1.05  AND consensus growing
  "Crowded"       consensus > 70 % of the cohort
  "Exit Liquidity" current price > VWAP × 1.20
"""

import math
import time
import logging
from typing import Optional

import pandas as pd

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Scoring weights (must sum to 100)
# ---------------------------------------------------------------------------
WEIGHT_CONSENSUS      = 40   # points
WEIGHT_RECENCY        = 35   # points
WEIGHT_CONCENTRATION  = 25   # points

# Recency decay: exponential with this half-life (in hours)
RECENCY_HALF_LIFE_HOURS = 24.0

# Status thresholds
CROWDED_THRESHOLD_PCT      = 70.0   # consensus % above which market is "Crowded"
EXIT_LIQ_DELTA_THRESHOLD   = 20.0   # delta-to-entry % above which "Exit Liquidity"
EARLY_DELTA_THRESHOLD      =  5.0   # delta-to-entry % below which could be "Early"

# Alert thresholds (also used by notifier.py)
ALERT_MIN_CONFIDENCE  = 70.0
ALERT_MAX_DELTA       =  5.0


# ===========================================================================
# Internal helpers
# ===========================================================================

def _recency_score(hours_since_trade: float) -> float:
    """
    Exponential decay score in [0, 1].

    f(t) = 2^( -t / half_life )

    At t=0      →  1.0   (trade just happened)
    At t=24 h   →  0.5   (one half-life)
    At t=72 h   →  0.125
    At t=∞      →  ~0
    """
    if hours_since_trade < 0:
        hours_since_trade = 0.0
    return math.pow(2.0, -hours_since_trade / RECENCY_HALF_LIFE_HOURS)


def _compute_vwap(trades: list[dict]) -> Optional[float]:
    """
    Volume-Weighted Average Price of a list of buy trades.

    VWAP = Σ(price_i × size_i) / Σ(size_i)

    Args:
        trades: List of trade dicts with at least 'price' and 'size'.

    Returns:
        VWAP as float, or None if no valid trades.
    """
    total_value  = 0.0
    total_volume = 0.0
    for t in trades:
        price = float(t.get("price", 0) or 0)
        size  = float(t.get("size",  0) or 0)
        if price > 0 and size > 0:
            total_value  += price * size
            total_volume += size

    if total_volume == 0:
        return None
    return total_value / total_volume


# ===========================================================================
# Core aggregation
# ===========================================================================

def aggregate_market_data(
    positions_by_address: dict[str, list],
    activity_by_address:  dict[str, list],
    current_prices:       dict[str, float],   # conditionId → price
    total_traders:        int = 100,
) -> pd.DataFrame:
    """
    Aggregates per-trader position and activity data into a per-market DataFrame.

    Args:
        positions_by_address : {address: [position_dict, …]}
        activity_by_address  : {address: [trade_dict, …]}
        current_prices       : {conditionId: float} – live prices
        total_traders        : Size of the cohort (denominator for consensus %)

    Returns:
        DataFrame with one row per market, columns:
            market_id, market_question, outcome, holders, consensus_pct,
            vwap_entry, current_price, delta_to_entry_pct,
            avg_concentration_pct, latest_trade_ts, recency_hours,
            confidence_score, status
    """
    now_ts = time.time()

    # -----------------------------------------------------------------------
    # Step 1: Roll up positions into per-market buckets
    # -----------------------------------------------------------------------
    # market_data maps conditionId → aggregation dict
    market_data: dict[str, dict] = {}

    for address, positions in positions_by_address.items():
        # Sum total portfolio value for this trader (used for concentration)
        total_portfolio_value = sum(
            float(p.get("currentValue") or p.get("value") or 0)
            for p in positions
        )

        for pos in positions:
            market_id = (
                pos.get("market")
                or pos.get("conditionId")
                or pos.get("questionId")
                or ""
            )
            if not market_id:
                continue

            position_value = float(pos.get("currentValue") or pos.get("value") or 0)
            avg_price      = float(pos.get("avgPrice") or pos.get("price") or 0)
            outcome        = pos.get("outcome", "YES")

            # Concentration: what fraction of this trader's portfolio is here?
            concentration = (
                position_value / total_portfolio_value
                if total_portfolio_value > 0 else 0.0
            )

            if market_id not in market_data:
                market_data[market_id] = {
                    "market_id":       market_id,
                    "market_question": (
                        pos.get("marketQuestion")
                        or pos.get("question")
                        or pos.get("title")
                        or market_id[:20]
                    ),
                    "outcome":             outcome,
                    "holders":             0,
                    "weighted_price_sum":  0.0,   # for VWAP over positions
                    "weighted_size_sum":   0.0,
                    "concentration_sum":   0.0,
                    "latest_trade_ts":     0,
                    "entry_trades":        [],    # raw trade dicts for VWAP
                }

            md = market_data[market_id]
            md["holders"]            += 1
            md["concentration_sum"]  += concentration

            # Accumulate weighted price from position data
            size = float(pos.get("size") or pos.get("shares") or 0)
            md["weighted_price_sum"] += avg_price * size
            md["weighted_size_sum"]  += size

    # -----------------------------------------------------------------------
    # Step 2: Augment with activity data for better VWAP & recency
    # -----------------------------------------------------------------------
    for address, trades in activity_by_address.items():
        for trade in trades:
            if trade.get("side", "BUY").upper() != "BUY":
                continue   # only consider buy trades for entry VWAP

            market_id = (
                trade.get("market")
                or trade.get("conditionId")
                or trade.get("questionId")
                or ""
            )
            if not market_id or market_id not in market_data:
                continue

            md = market_data[market_id]
            md["entry_trades"].append(trade)

            # Track most recent trade timestamp for recency scoring
            ts = int(trade.get("timestamp") or trade.get("createdAt") or 0)
            if ts > md["latest_trade_ts"]:
                md["latest_trade_ts"] = ts

    # -----------------------------------------------------------------------
    # Step 3: Compute derived metrics and scores for each market
    # -----------------------------------------------------------------------
    rows = []

    for market_id, md in market_data.items():
        holders       = md["holders"]
        consensus_pct = (holders / total_traders) * 100.0 if total_traders > 0 else 0.0

        # VWAP: prefer activity-based (more granular) if available
        if md["entry_trades"]:
            vwap = _compute_vwap(md["entry_trades"])
        elif md["weighted_size_sum"] > 0:
            vwap = md["weighted_price_sum"] / md["weighted_size_sum"]
        else:
            vwap = None

        current_price = current_prices.get(market_id)

        # Delta-to-Entry: positive means current > entry (paper gain)
        if vwap and vwap > 0 and current_price is not None:
            delta_pct = ((current_price - vwap) / vwap) * 100.0
        else:
            delta_pct = None

        # Average concentration across all holders
        avg_concentration_pct = (
            (md["concentration_sum"] / holders) * 100.0
            if holders > 0 else 0.0
        )

        # Recency
        latest_ts = md["latest_trade_ts"]
        if latest_ts > 0:
            hours_since = (now_ts - latest_ts) / 3600.0
        else:
            hours_since = 999.0   # very stale → near-zero recency score

        # ── Sub-scores (each normalised to their weight ceiling) ──────────
        #   Consensus:     100 % of cohort → 40 pts; 0 % → 0 pts
        score_consensus     = (consensus_pct / 100.0) * WEIGHT_CONSENSUS

        #   Recency:       exponential decay mapped to 35 pts
        score_recency       = _recency_score(hours_since) * WEIGHT_RECENCY

        #   Concentration: 20 %+ average concentration → full 25 pts (cap)
        capped_conc         = min(avg_concentration_pct / 20.0, 1.0)
        score_concentration = capped_conc * WEIGHT_CONCENTRATION

        confidence_score = round(score_consensus + score_recency + score_concentration, 1)

        # ── Status tag ────────────────────────────────────────────────────
        status = _determine_status(consensus_pct, delta_pct)

        rows.append({
            "market_id":           market_id,
            "market_question":     md["market_question"],
            "outcome":             md["outcome"],
            "holders":             holders,
            "consensus_pct":       round(consensus_pct, 1),
            "vwap_entry":          round(vwap, 4) if vwap is not None else None,
            "current_price":       round(current_price, 4) if current_price is not None else None,
            "delta_to_entry_pct":  round(delta_pct, 2) if delta_pct is not None else None,
            "avg_concentration_pct": round(avg_concentration_pct, 1),
            "latest_trade_ts":     latest_ts,
            "recency_hours":       round(hours_since, 1),
            "confidence_score":    confidence_score,
            "status":              status,
        })

    # -----------------------------------------------------------------------
    # Step 4: Build DataFrame, sort by confidence descending
    # -----------------------------------------------------------------------
    if not rows:
        logger.warning("No market data produced – returning empty DataFrame")
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    df.sort_values("confidence_score", ascending=False, inplace=True)
    df.reset_index(drop=True, inplace=True)

    logger.info("Aggregated %d unique markets", len(df))
    return df


def _determine_status(consensus_pct: float, delta_pct: Optional[float]) -> str:
    """
    Apply the waterfall status logic:

    Priority order (highest risk surfaced first):
      1. Exit Liquidity  – current price already >20 % above smart-money entry
      2. Crowded         – more than 70 % of the cohort holds this position
      3. Early           – sub-5 % delta, consensus still building
      4. Watching        – default / catch-all

    Args:
        consensus_pct : Percentage of cohort holding (0–100).
        delta_pct     : (current − VWAP) / VWAP × 100, or None if unknown.

    Returns:
        One of: "Exit Liquidity", "Crowded", "Early", "Watching"
    """
    if delta_pct is not None and delta_pct > EXIT_LIQ_DELTA_THRESHOLD:
        return "Exit Liquidity"

    if consensus_pct > CROWDED_THRESHOLD_PCT:
        return "Crowded"

    if delta_pct is not None and delta_pct < EARLY_DELTA_THRESHOLD:
        return "Early"

    return "Watching"


# ===========================================================================
# Alert filtering
# ===========================================================================

def filter_alert_candidates(df: pd.DataFrame) -> pd.DataFrame:
    """
    Return rows that meet the Discord alert trigger criteria:
      - Confidence Score > ALERT_MIN_CONFIDENCE (70)
      - Delta-to-Entry   < ALERT_MAX_DELTA      (5 %)

    Args:
        df: Full scored DataFrame from aggregate_market_data().

    Returns:
        Filtered DataFrame (may be empty).
    """
    if df.empty:
        return df

    mask = (
        (df["confidence_score"]   > ALERT_MIN_CONFIDENCE) &
        (df["delta_to_entry_pct"] < ALERT_MAX_DELTA)
    )
    return df[mask].copy()


# ===========================================================================
# Display helpers
# ===========================================================================

def build_display_df(df: pd.DataFrame) -> pd.DataFrame:
    """
    Reshape and rename the raw scored DataFrame into the form expected by
    the Streamlit table.

    Columns returned:
        Market Event | Consensus (X/100) | Avg Entry (VWAP) |
        Current Price | Concentration % | Confidence Score | Status
    """
    if df.empty:
        return df

    display = pd.DataFrame()

    display["Market Event"]      = df["market_question"].str[:80]   # truncate for readability
    display["Outcome"]           = df["outcome"]
    display["Consensus (X/100)"] = df.apply(
        lambda r: f"{r['holders']}/100  ({r['consensus_pct']:.0f}%)", axis=1
    )
    display["Avg Entry (VWAP)"]  = df["vwap_entry"].apply(
        lambda v: f"${v:.3f}" if pd.notna(v) else "—"
    )
    display["Current Price"]     = df["current_price"].apply(
        lambda v: f"${v:.3f}" if pd.notna(v) else "—"
    )
    display["Δ to Entry"]        = df["delta_to_entry_pct"].apply(
        lambda v: f"{v:+.1f}%" if pd.notna(v) else "—"
    )
    display["Concentration %"]   = df["avg_concentration_pct"].apply(lambda v: f"{v:.1f}%")
    display["Confidence Score"]  = df["confidence_score"].apply(lambda v: f"{v:.1f}")
    display["Status"]            = df["status"]

    # Carry the raw market_id through so the UI can build hyperlinks
    display["_market_id"]        = df["market_id"]

    return display
