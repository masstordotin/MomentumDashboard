"""
refresh_portfolio_prices.py

Refreshes portfolio-prices.json with the latest available price for every
symbol currently tracked in portfolio-data.json (watchlist + holdings + open
paper trades). This is what lets the Portfolio tab show a moving "current
price" for stocks that aren't in that day's momentum-picks.json screen -
without it, those prices are frozen at whatever was typed in when added.

Uses NSE's official daily bhavcopy for the latest settled close, then Yahoo
Finance as a per-symbol fallback for symbols missing from that file. Both
requests use Python's standard library and need no API key.

Usage:
    python refresh_portfolio_prices.py

Intended to run on a schedule via GitHub Actions
(.github/workflows/refresh-portfolio.yml), but can also be run manually for
a one-off refresh.
"""

import json
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote
from urllib.request import Request, urlopen

from refresh_momentum_picks import fetch_bhavcopy

PORTFOLIO_FILE = "portfolio-data.json"
OUTPUT_FILE = "portfolio-prices.json"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range={range_}&interval={interval}"
YAHOO_REQUEST_RETRIES = 2
YAHOO_REQUEST_TIMEOUT = 10

# NSE trades in India Standard Time; every "asOf" date we stamp is anchored to
# IST midnight (not left as a bare UTC-parsed date) so the label can't drift
# by a calendar day depending on the viewer's browser timezone.
IST_OFFSET = timedelta(hours=5, minutes=30)

HEADERS = {
    "User-Agent": "Mozilla/5.0 MomentumDashboard/1.0",
    "Accept": "application/json,text/plain,*/*",
}


def fetch_json(url: str, timeout: int = 20) -> Dict[str, Any]:
    req = Request(url, headers=HEADERS)
    for attempt in range(YAHOO_REQUEST_RETRIES):
        try:
            with urlopen(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:
            if attempt == YAHOO_REQUEST_RETRIES - 1:
                raise
            time.sleep(0.75 * (2 ** attempt))


def yahoo_symbol(nse_symbol: str) -> str:
    return quote(f"{nse_symbol}.NS", safe="")


def epoch_to_ist_asof(epoch_seconds: float) -> str:
    ist_date = (datetime.fromtimestamp(epoch_seconds, tz=timezone.utc) + IST_OFFSET).date()
    return f"{ist_date.isoformat()}T00:00:00+05:30"


def latest_close_with_date(raw: Dict[str, Any]) -> Tuple[Optional[float], Optional[str]]:
    """Returns (price, asOf) for the most recent non-null close, where asOf is
    the actual trading-day date of that candle (from Yahoo's own timestamp) -
    NOT the time this script happened to run. Getting this wrong is exactly
    what caused prices to be mislabeled with the wrong date previously."""
    try:
        result = raw["chart"]["result"][0]
        timestamps = result.get("timestamp") or []
        closes = result["indicators"]["quote"][0].get("close", [])
    except (KeyError, IndexError, TypeError):
        return None, None
    for ts, value in zip(reversed(timestamps), reversed(closes)):
        if value is not None:
            return round(float(value), 2), epoch_to_ist_asof(ts)
    return None, None


def fetch_current_price(symbol: str) -> Tuple[Optional[float], Optional[str], Optional[str]]:
    """Tries recent intraday bars first (freshest during market hours),
    falls back to the most recent daily close (weekends/holidays/pre-open).
    Returns (price, asOf, error) - asOf reflects the real date of whichever
    candle was actually used, however far back that ends up being. `error` is
    populated only when neither Yahoo endpoint supplied a usable price."""
    symbol_q = yahoo_symbol(symbol)
    try:
        raw = fetch_json(YAHOO_CHART_URL.format(symbol=symbol_q, range_="5d", interval="15m"), timeout=YAHOO_REQUEST_TIMEOUT)
        price, as_of = latest_close_with_date(raw)
        if price is not None:
            return price, as_of, None
    except Exception as exc:
        intraday_error = str(exc)
    else:
        intraday_error = "Yahoo returned no intraday candles"
    try:
        raw = fetch_json(YAHOO_CHART_URL.format(symbol=symbol_q, range_="10d", interval="1d"), timeout=YAHOO_REQUEST_TIMEOUT)
        price, as_of = latest_close_with_date(raw)
        if price is not None:
            return price, as_of, None
        return None, None, "Yahoo returned no daily candles"
    except Exception as exc:
        return None, None, f"Yahoo failed (intraday: {intraday_error}; daily: {exc})"


def collect_tracked_symbols(portfolio: Dict[str, Any]) -> List[str]:
    symbols = set()
    for item in portfolio.get("watchlist", []):
        if item.get("symbol"):
            symbols.add(item["symbol"].upper())
    for item in portfolio.get("holdings", []):
        if item.get("symbol"):
            symbols.add(item["symbol"].upper())
    for item in portfolio.get("paperTrades", []):
        if item.get("status") == "open" and item.get("symbol"):
            symbols.add(item["symbol"].upper())
    return sorted(symbols)


def main() -> None:
    try:
        with open(PORTFOLIO_FILE, "r", encoding="utf-8") as f:
            portfolio = json.load(f)
    except FileNotFoundError:
        print(f"{PORTFOLIO_FILE} not found - nothing to refresh.")
        return

    symbols = collect_tracked_symbols(portfolio)
    if not symbols:
        print("No tracked symbols in watchlist/holdings/open paper trades - nothing to fetch.")
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            json.dump({"updatedAt": datetime.now(timezone.utc).isoformat(), "prices": {}}, f, indent=2)
            f.write("\n")
        return

    prices: Dict[str, Dict[str, Any]] = {}
    now_iso = datetime.now(timezone.utc).isoformat()

    # NSE publishes one settlement file covering the full market. Fetch it
    # once, instead of making hundreds of per-symbol requests to Yahoo.
    nse_prices = fetch_bhavcopy(max_lookback_days=7, retries=2) or {}
    try:
        with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
            previous_prices = json.load(f).get("prices", {})
    except (FileNotFoundError, json.JSONDecodeError, AttributeError):
        previous_prices = {}

    for symbol in symbols:
        nse_row = nse_prices.get(symbol)
        if nse_row:
            prices[symbol] = {"price": round(float(nse_row["close"]), 2), "asOf": nse_row["asOf"], "source": "NSE"}
            continue

        price, as_of, yahoo_error = fetch_current_price(symbol)
        if price is not None:
            prices[symbol] = {"price": price, "asOf": as_of or now_iso, "source": "Yahoo"}
        elif symbol in previous_prices:
            prices[symbol] = previous_prices[symbol]
            print(f"stale {symbol}: kept previous price; {yahoo_error or 'no usable data from NSE or Yahoo'}")
        else:
            print(f"skip {symbol}: no usable NSE or Yahoo price; {yahoo_error or 'NSE symbol not found'}")

    output = {"updatedAt": now_iso, "prices": prices}
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
        f.write("\n")

    print(f"wrote {len(prices)}/{len(symbols)} prices to {OUTPUT_FILE} at {now_iso}")


if __name__ == "__main__":
    main()
