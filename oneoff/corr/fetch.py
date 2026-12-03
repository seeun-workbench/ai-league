"""One-off: download 1 year of daily closes for watchlist stocks (no Claude API calls)."""
import time
from pathlib import Path

import pandas as pd
import yfinance as yf

TICKERS = {
    "034020.KS": "doosan_enerbility",
    "047810.KS": "kai",
    "088350.KS": "hanwha_life",
    "036570.KS": "ncsoft",
    "^KS11": "kospi",
    "JOBY": "joby",
    "CMG": "chipotle",
    "RKLB": "rocket_lab",
    "^GSPC": "sp500",
}

out = Path(__file__).parent / "out"
out.mkdir(exist_ok=True)

frames = {}
for t, name in TICKERS.items():
    for attempt in range(3):
        try:
            h = yf.Ticker(t).history(period="1y", interval="1d", auto_adjust=True)
            if not h.empty:
                s = h["Close"].copy()
                s.index = s.index.tz_localize(None).normalize()
                frames[name] = s
                break
        except Exception as e:  # noqa: BLE001
            print(f"{t} attempt {attempt + 1} failed: {e}")
        time.sleep(2)
    print(t, len(frames.get(name, [])), "rows")

df = pd.DataFrame(frames).sort_index()
df.index.name = "date"
df.to_csv(out / "closes.csv")
print(df.tail())
