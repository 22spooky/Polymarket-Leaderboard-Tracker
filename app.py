"""
app.py
------
Main Streamlit dashboard for the Polymarket Top-100 Trader Tracker.

Layout
──────
  Sidebar  : Configuration (webhook URL, refresh interval, filters)
  Header   : KPI metric cards
  Main     : Colour-coded data table + status legend
  Footer   : Last-refresh timestamp, rate-limit info

Run with:
    streamlit run app.py
"""

import logging
import os
import time
from datetime import datetime, timezone

import pandas as pd
import streamlit as st
from dotenv import load_dotenv

# ── Local modules ────────────────────────────────────────────────────────────
from api_client import fetch_all_trader_data, fetch_market_price
from analyzer   import aggregate_market_data, filter_alert_candidates, build_display_df
from notifier   import send_batch_alerts, send_summary_alert

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level  = logging.INFO,
    format = "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Environment / secrets
# ---------------------------------------------------------------------------
load_dotenv()   # reads .env file if present

DEFAULT_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
DEFAULT_REFRESH_S   = int(os.getenv("REFRESH_INTERVAL_SECONDS", "300"))   # 5 min

# ---------------------------------------------------------------------------
# Streamlit page config  (must be first st.* call)
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title    = "Polymarket Top-100 Tracker",
    page_icon     = "📊",
    layout        = "wide",
    initial_sidebar_state = "expanded",
)

# ---------------------------------------------------------------------------
# Session-state initialisation
# ---------------------------------------------------------------------------
if "already_alerted"  not in st.session_state:
    st.session_state.already_alerted = set()     # market_ids already Discord-alerted

if "last_df"          not in st.session_state:
    st.session_state.last_df = pd.DataFrame()    # cached scored DataFrame

if "last_refresh_ts"  not in st.session_state:
    st.session_state.last_refresh_ts = None       # datetime of last successful pull

if "is_loading"       not in st.session_state:
    st.session_state.is_loading = False


# ===========================================================================
# Styling helpers
# ===========================================================================

def _status_badge(status: str) -> str:
    """Wrap a status string in an HTML badge span with appropriate colour."""
    color_map = {
        "Early":          ("#1a472a", "#2ecc71"),    # dark-green bg, green text
        "Crowded":        ("#7d6608", "#f1c40f"),    # dark-yellow bg, yellow text
        "Exit Liquidity": ("#641e16", "#e74c3c"),    # dark-red bg, red text
        "Watching":       ("#1a2636", "#3498db"),    # dark-blue bg, blue text
    }
    bg, fg = color_map.get(status, ("#2c2c2c", "#ffffff"))
    return (
        f'<span style="background-color:{bg}; color:{fg}; '
        f'padding:2px 8px; border-radius:4px; font-size:0.85em; '
        f'font-weight:600;">{status}</span>'
    )


def _delta_color(delta_str: str) -> str:
    """
    Return an HTML-coloured delta string:
      negative / small positive → green (good entry)
      large positive            → red   (missed move)
    """
    if delta_str in ("—", "N/A"):
        return delta_str
    try:
        val = float(delta_str.replace("%", "").replace("+", ""))
        if val < 5:
            colour = "#2ecc71"     # green
        elif val < 15:
            colour = "#f39c12"     # orange
        else:
            colour = "#e74c3c"     # red
        return f'<span style="color:{colour}; font-weight:600;">{delta_str}</span>'
    except ValueError:
        return delta_str


def _confidence_bar(score_str: str) -> str:
    """Render the confidence score as a mini progress bar + number."""
    try:
        val = float(score_str)
    except ValueError:
        return score_str

    if val >= 70:
        bar_colour = "#2ecc71"
    elif val >= 40:
        bar_colour = "#f39c12"
    else:
        bar_colour = "#e74c3c"

    pct = min(val, 100)
    bar = (
        f'<div style="display:flex; align-items:center; gap:6px;">'
        f'<div style="flex:1; background:#2c2c2c; border-radius:4px; height:8px;">'
        f'<div style="width:{pct}%; background:{bar_colour}; '
        f'border-radius:4px; height:8px;"></div></div>'
        f'<span style="font-size:0.85em; font-weight:600; color:{bar_colour};">'
        f'{val:.1f}</span></div>'
    )
    return bar


# ===========================================================================
# Data loading (cached with TTL)
# ===========================================================================

@st.cache_data(ttl=DEFAULT_REFRESH_S, show_spinner=False)
def load_data(top_n: int = 100) -> pd.DataFrame:
    """
    Fetch and process all trader data.  Results are cached for TTL seconds
    so repeated UI interactions don't hammer the API.

    Returns:
        Scored DataFrame from aggregate_market_data().
    """
    logger.info("Starting full data refresh …")

    traders, positions_by_addr, activity_by_addr = fetch_all_trader_data(top_n=top_n)

    # Collect unique market IDs across all positions to fetch live prices
    all_market_ids: set[str] = set()
    for positions in positions_by_addr.values():
        for pos in positions:
            mid = (
                pos.get("market")
                or pos.get("conditionId")
                or pos.get("questionId")
                or ""
            )
            if mid:
                all_market_ids.add(mid)

    logger.info("Fetching live prices for %d unique markets …", len(all_market_ids))
    current_prices: dict[str, float] = {}
    for market_id in all_market_ids:
        price = fetch_market_price(market_id)
        if price is not None:
            current_prices[market_id] = price

    df = aggregate_market_data(
        positions_by_address = positions_by_addr,
        activity_by_address  = activity_by_addr,
        current_prices       = current_prices,
        total_traders        = len(traders) or top_n,
    )

    logger.info("Data refresh complete: %d markets", len(df))
    return df


# ===========================================================================
# Sidebar
# ===========================================================================

def render_sidebar() -> dict:
    """Render the sidebar and return the current user settings as a dict."""
    st.sidebar.title("⚙️ Settings")

    webhook_url = st.sidebar.text_input(
        label       = "Discord Webhook URL",
        value       = DEFAULT_WEBHOOK_URL,
        type        = "password",
        help        = "Paste your Discord channel webhook URL here.",
    )

    st.sidebar.divider()

    send_alerts = st.sidebar.toggle(
        label = "Enable Discord Alerts",
        value = bool(webhook_url),
        help  = "Send embeds to Discord when Confidence > 70 & Δ < 5%.",
    )

    send_heartbeat = st.sidebar.toggle(
        label = "Heartbeat Summary",
        value = False,
        help  = "Send a summary message each refresh cycle.",
    )

    st.sidebar.divider()
    st.sidebar.subheader("🔍 Filters")

    min_confidence = st.sidebar.slider(
        label = "Min. Confidence Score",
        min_value = 0,
        max_value = 100,
        value     = 0,
        step      = 5,
    )

    status_filter = st.sidebar.multiselect(
        label   = "Status",
        options = ["Early", "Watching", "Crowded", "Exit Liquidity"],
        default = ["Early", "Watching", "Crowded", "Exit Liquidity"],
    )

    st.sidebar.divider()

    top_n = st.sidebar.selectbox(
        label   = "Trader cohort size",
        options = [25, 50, 100],
        index   = 2,
        help    = "Smaller values refresh faster.",
    )

    refresh_btn = st.sidebar.button("🔄 Force Refresh", use_container_width=True)

    st.sidebar.divider()
    st.sidebar.caption(
        "ℹ️ **Disclaimer**: This tool is for informational purposes only. "
        "Nothing here constitutes financial advice. "
        "Prediction markets are high-risk instruments."
    )

    return {
        "webhook_url":    webhook_url,
        "send_alerts":    send_alerts,
        "send_heartbeat": send_heartbeat,
        "min_confidence": min_confidence,
        "status_filter":  status_filter,
        "top_n":          top_n,
        "refresh_btn":    refresh_btn,
    }


# ===========================================================================
# KPI cards
# ===========================================================================

def render_kpi_row(df: pd.DataFrame) -> None:
    """Render a row of metric cards summarising the dataset."""
    if df.empty:
        st.warning("No data available – check API connectivity or wait for a refresh.")
        return

    total_markets    = len(df)
    early_count      = (df["status"] == "Early").sum()
    alert_count      = (
        (df["confidence_score"] > 70) &
        (df["delta_to_entry_pct"].fillna(999) < 5)
    ).sum()
    avg_confidence   = df["confidence_score"].mean()
    crowded_count    = (df["status"] == "Crowded").sum()
    exit_liq_count   = (df["status"] == "Exit Liquidity").sum()

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("📊 Markets Tracked",    total_markets)
    c2.metric("🟢 Early Entries",      early_count)
    c3.metric("🚨 Alert Candidates",   alert_count)
    c4.metric("📈 Avg Confidence",     f"{avg_confidence:.1f}")
    c5.metric("🟡 Crowded",            crowded_count)
    c6.metric("🔴 Exit Liquidity",     exit_liq_count)


# ===========================================================================
# Main table
# ===========================================================================

def render_table(df: pd.DataFrame, settings: dict) -> None:
    """
    Apply user filters, transform to display form, and render as an
    HTML table with colour-coded Status, Δ-to-Entry, and Confidence bars.
    """
    if df.empty:
        st.info("Waiting for data …")
        return

    # ── Apply sidebar filters ────────────────────────────────────────────
    filtered = df.copy()

    if settings["min_confidence"] > 0:
        filtered = filtered[filtered["confidence_score"] >= settings["min_confidence"]]

    if settings["status_filter"]:
        filtered = filtered[filtered["status"].isin(settings["status_filter"])]

    if filtered.empty:
        st.info("No markets match the current filter settings.")
        return

    # ── Build display DataFrame ──────────────────────────────────────────
    display = build_display_df(filtered)

    # ── Apply HTML formatting to specific columns ────────────────────────
    display["Status"]           = display["Status"].apply(_status_badge)
    display["Δ to Entry"]       = display["Δ to Entry"].apply(_delta_color)
    display["Confidence Score"] = display["Confidence Score"].apply(_confidence_bar)

    # Drop the internal market_id helper column before display
    display_clean = display.drop(columns=["_market_id"], errors="ignore")

    # ── Render as HTML table ─────────────────────────────────────────────
    html_table = display_clean.to_html(
        escape    = False,
        index     = False,
        border    = 0,
        classes   = "poly-table",
    )

    # Inject table CSS
    table_css = """
    <style>
    .poly-table {
        width: 100%;
        border-collapse: collapse;
        font-size: 0.85rem;
        font-family: 'Inter', sans-serif;
    }
    .poly-table th {
        background: #1a1a2e;
        color: #a0aec0;
        text-align: left;
        padding: 10px 12px;
        font-weight: 600;
        border-bottom: 2px solid #2d3748;
        white-space: nowrap;
    }
    .poly-table td {
        padding: 9px 12px;
        border-bottom: 1px solid #2d3748;
        vertical-align: middle;
        color: #e2e8f0;
    }
    .poly-table tr:hover td {
        background: #16213e;
    }
    </style>
    """

    st.markdown(table_css + html_table, unsafe_allow_html=True)


# ===========================================================================
# Status legend
# ===========================================================================

def render_legend() -> None:
    """Render a compact legend below the table."""
    st.markdown("---")
    cols = st.columns(4)

    legend = [
        ("🟢 Early",          "Consensus growing · Δ-to-Entry < 5%.  Potentially ahead of the crowd."),
        ("🟡 Crowded",        "More than 70% of the top-100 cohort holds this position."),
        ("🔴 Exit Liquidity", "Current price > 20% above smart-money VWAP entry.  Late entry risk."),
        ("🔵 Watching",       "Signal present but no urgent trigger. Continue monitoring."),
    ]

    for col, (title, desc) in zip(cols, legend):
        with col:
            st.markdown(f"**{title}**")
            st.caption(desc)


# ===========================================================================
# Main app entry point
# ===========================================================================

def main() -> None:
    # ── Page header ──────────────────────────────────────────────────────────
    st.title("📊 Polymarket Top-100 Trader Tracker")
    st.caption(
        "Tracks the top 100 traders (30-day PnL) and surfaces high-conviction, "
        "early-entry opportunities.  Data refreshes automatically.  "
        "**Not financial advice.**"
    )

    # ── Sidebar ──────────────────────────────────────────────────────────────
    settings = render_sidebar()

    # ── Force-refresh clears the cache ───────────────────────────────────────
    if settings["refresh_btn"]:
        st.cache_data.clear()
        st.session_state.already_alerted = set()    # reset dedup set on manual refresh
        st.rerun()

    # ── Load data (cached) ───────────────────────────────────────────────────
    with st.spinner("Fetching trader data from Polymarket …  (this may take a minute)"):
        try:
            df = load_data(top_n=settings["top_n"])
            st.session_state.last_df         = df
            st.session_state.last_refresh_ts = datetime.now(timezone.utc)
        except Exception as exc:
            logger.exception("Data load failed: %s", exc)
            st.error(f"Failed to load data: {exc}")
            df = st.session_state.last_df   # fall back to previous snapshot

    # ── KPI row ──────────────────────────────────────────────────────────────
    render_kpi_row(df)

    st.divider()

    # ── Discord alert dispatch ───────────────────────────────────────────────
    if settings["send_alerts"] and settings["webhook_url"] and not df.empty:
        alert_df = filter_alert_candidates(df)
        st.session_state.already_alerted = send_batch_alerts(
            webhook_url     = settings["webhook_url"],
            alert_df        = alert_df,
            already_alerted = st.session_state.already_alerted,
        )

        if settings["send_heartbeat"] and st.session_state.last_refresh_ts:
            send_summary_alert(
                webhook_url   = settings["webhook_url"],
                total_markets = len(df),
                alert_count   = len(alert_df),
                refresh_ts    = st.session_state.last_refresh_ts.strftime("%Y-%m-%d %H:%M UTC"),
            )

    # ── Main table ───────────────────────────────────────────────────────────
    col_table, col_info = st.columns([4, 1])

    with col_table:
        st.subheader("Active Markets")
        render_table(df, settings)

    with col_info:
        st.subheader("ℹ️ Score Guide")
        st.markdown("""
**Confidence (0–100)**

| Component | Weight |
|-----------|--------|
| Consensus | 40 pts |
| Recency   | 35 pts |
| Concentration | 25 pts |

**Recency Decay**
Exponential with 24 h half-life.

**VWAP Entry**
Volume-weighted average of buy trades across the cohort.

**Δ to Entry**
`(price − VWAP) / VWAP × 100`

Negative = cheaper than cohort's average buy-in.
        """)

        if st.session_state.last_refresh_ts:
            st.caption(
                f"Last refresh: "
                f"{st.session_state.last_refresh_ts.strftime('%H:%M:%S UTC')}"
            )

    # ── Legend ───────────────────────────────────────────────────────────────
    render_legend()

    # ── Auto-refresh via Streamlit's experimental rerun ──────────────────────
    # Polls every DEFAULT_REFRESH_S seconds.  Cache TTL ensures the API is
    # not hit more often than needed.
    st.markdown("---")
    refresh_in = DEFAULT_REFRESH_S
    st.caption(
        f"⏱ Dashboard auto-refreshes every {refresh_in // 60} min "
        f"| Rate limit: ≤ 140 req / 10 s"
    )

    time.sleep(refresh_in)
    st.rerun()


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    main()
