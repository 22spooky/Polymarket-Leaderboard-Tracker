# Polymarket Top-100 Trader Tracker

A Python-based intelligence tool that monitors the top 100 Polymarket traders
(by 30-day PnL) and surfaces high-conviction, early-entry opportunities — no
automated execution, analysis only.

---

## Architecture

```
polymarket_tracker/
├── api_client.py      # Polymarket Data API + Gamma API fetching, rate limiting
├── analyzer.py        # Pandas-based scoring, VWAP, Delta-to-Entry, status logic
├── notifier.py        # Discord webhook alert sender
├── app.py             # Streamlit dashboard (entry point)
├── requirements.txt
├── .env.example       # Copy → .env and fill in secrets
└── README.md
```

---

## Quick Start

### 1. Clone / download

```bash
git clone <your-repo-url>
cd polymarket_tracker
```

### 2. Create a virtual environment (recommended)

```bash
python -m venv .venv
source .venv/bin/activate      # Linux / macOS
.venv\Scripts\activate         # Windows
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Configure secrets

```bash
cp .env.example .env
# Edit .env with your Discord webhook URL
```

### 5. Run the dashboard

```bash
streamlit run app.py
```

Open `http://localhost:8501` in your browser.

---

## Scoring Model

### Confidence Score (0–100)

| Component     | Weight | Logic                                                              |
|---------------|--------|--------------------------------------------------------------------|
| Consensus     | 40 pts | % of top-100 cohort holding the market                            |
| Recency       | 35 pts | Exponential decay `2^(-t/24h)` on hours since last relevant trade |
| Concentration | 25 pts | Avg position value as % of each holder's total portfolio (caps at 20%) |

### Delta-to-Entry

```
Δ = (current_price − VWAP_entry) / VWAP_entry × 100
```

- **Negative** → market is cheaper than smart-money's average entry (early)
- **Positive** → market has moved above the cohort's cost basis

### Status Tags

| Status         | Condition                                          | Colour |
|----------------|----------------------------------------------------|--------|
| Early          | Consensus growing AND Δ < 5 %                     | 🟢 Green  |
| Crowded        | > 70 % of cohort holds this position              | 🟡 Yellow |
| Exit Liquidity | Current price > 20 % above VWAP                  | 🔴 Red    |
| Watching       | Signal present, no urgent trigger                 | 🔵 Blue   |

---

## Discord Alerts

Alerts fire when **both** conditions are met:
- Confidence Score > 70
- Delta-to-Entry < 5 %

Each alert includes: market name (linked), current price, VWAP, consensus,
concentration, confidence, and status — formatted as a rich Discord embed.

A per-session deduplication set prevents the same market from being alerted
twice unless you force-refresh.

---

## Rate Limiting

The Polymarket Data API enforces ~150 requests per 10-second window per IP.
`api_client.py` implements a **sliding-window token bucket** that:

- Tracks all request timestamps in a rolling list
- Sleeps proactively when the budget is close to exhausted
- Backs off exponentially on HTTP 429 responses
- Maintains a minimum 70 ms gap between consecutive calls

With 100 traders × 2 endpoints each = 200 API calls per refresh cycle, plus
~N market price lookups via the Gamma API. Expect a full refresh to take
**2–4 minutes** at safe rate limits.

---

## Environment Variables

| Variable                   | Default | Description                              |
|----------------------------|---------|------------------------------------------|
| `DISCORD_WEBHOOK_URL`      | —       | Your Discord channel webhook URL         |
| `REFRESH_INTERVAL_SECONDS` | 300     | Seconds between dashboard data refreshes |

---

## Disclaimer

This tool is for **informational and educational purposes only**. Nothing
displayed or sent by this tool constitutes financial advice. Prediction markets
carry significant risk of total loss. Always do your own research.
