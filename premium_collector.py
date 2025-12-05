#!/usr/bin/env python3
"""
premium_collector.py

Track BTC 15m markets and log, for each outcome, the FIRST time its buy price
reaches at/above certain “premium” levels (e.g. 0.80, 0.85, 0.90).

Logged events go to data/premium_hits.jsonl, one JSON per line.
"""

import time
import json
from pathlib import Path
from datetime import datetime, timezone

from collector import discover_btc_15m_markets, get_best_price

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)

PREMIUM_THRESHOLDS = (0.80, 0.85, 0.90)  # 80c, 85c, 90c


def log_premium_event(event: dict) -> None:
    """
    Append a JSON line to data/premium_hits.jsonl, stamping ts_iso.
    """
    event["ts_iso"] = datetime.now(timezone.utc).isoformat()
    out_path = DATA_DIR / "premium_hits.jsonl"
    with out_path.open("a") as f:
        f.write(json.dumps(event) + "\n")


def main_loop() -> None:
    """
    Main polling loop:

    - Discover current/future BTC 15m markets (same as collector.py).
    - For each outcome token, poll best BUY price.
    - For each PREMIUM_THRESHOLDS level T:
        If price >= T and we haven't seen (market, token, T) before, log it.
    """
    # seen[(market_id, token_id, thresh)] = True once we log the first hit
    seen_hits: dict[tuple[str, str, float], bool] = {}

    while True:
        try:
            markets = discover_btc_15m_markets()
        except Exception as e:
            print(f"[premium] discover error: {e}", flush=True)
            time.sleep(3)
            continue

        print(f"[premium] tracking {len(markets)} BTC 15m market(s).", flush=True)

        for market_id, info in markets.items():
            slug = info.get("slug", "")
            question = info.get("question", "")

            for token_id, outcome_label in info["tokens"]:
                price = get_best_price(token_id)
                if price is None:
                    continue

                # Debug print so you can compare vs UI
                try:
                    dbg_price = f"{price:.4f}"
                except Exception:
                    dbg_price = str(price)
                print(
                    f"[premium] slug={slug} outcome={outcome_label} price={dbg_price}",
                    flush=True,
                )

                for thresh in PREMIUM_THRESHOLDS:
                    key = (market_id, token_id, float(thresh))
                    if price >= thresh and not seen_hits.get(key, False):
                        seen_hits[key] = True

                        msg = (
                            f"[premium] hit: market={market_id} slug={slug} "
                            f"outcome='{outcome_label}' "
                            f"thresh={thresh:.2f} price={price:.4f}"
                        )
                        print(msg, flush=True)

                        log_premium_event(
                            {
                                "event": "premium_hit",
                                "market_id": market_id,
                                "slug": slug,
                                "question": question,
                                "token_id": token_id,
                                "outcome": outcome_label,
                                "thresh": float(thresh),
                                "hit_price": price,
                            }
                        )

        # Poll every 3 seconds (same as tail collector)
        time.sleep(3)


if __name__ == "__main__":
    main_loop()
