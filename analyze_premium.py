#!/usr/bin/env python3
"""
analyze_premium.py

Analyze premium_hits.jsonl and compute win rates for the first outcome
to reach each premium price level (0.80, 0.85, 0.90, etc.).
"""

import json
from pathlib import Path

import requests
from datetime import datetime

GAMMA_BASE = "https://gamma-api.polymarket.com"
DATA_DIR = Path("data")


def load_premium_hits():
    hits = []
    path = DATA_DIR / "premium_hits.jsonl"
    if not path.exists():
        print("No premium_hits.jsonl yet – run premium_collector.py first.")
        return hits

    with path.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                hits.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return hits


def parse_ts(ts_str: str | None):
    if not ts_str:
        return None
    try:
        # Handle timezone-aware ISO strings
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
    except Exception:
        return None


def get_resolution(market_id: str, cache: dict):
    """
    Fetch final resolution info from Gamma for a given market.

    Returns:
        {"closed": bool, "winner_outcome": str | None}
    """
    if market_id in cache:
        return cache[market_id]

    try:
        r = requests.get(f"{GAMMA_BASE}/markets/{market_id}", timeout=10)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"[res] error fetching market {market_id}: {e}")
        cache[market_id] = {"closed": False, "winner_outcome": None}
        return cache[market_id]

    m = r.json()

    outcomes_raw = m.get("outcomes", "")
    prices_raw = m.get("outcomePrices", "")

    outcomes = [o.strip() for o in outcomes_raw.split(",") if o.strip()]
    price_strs = [p.strip() for p in prices_raw.split(",") if p.strip()]

    prices: list[float] = []
    for p in price_strs:
        try:
            prices.append(float(p))
        except ValueError:
            prices.append(0.0)

    if not outcomes or not prices or len(outcomes) != len(prices):
        cache[market_id] = {"closed": False, "winner_outcome": None}
        return cache[market_id]

    # Winner = highest final price
    winner_idx = max(range(len(prices)), key=lambda i: prices[i])
    winner_outcome = outcomes[winner_idx]

    res = {
        "closed": m.get("closed", False),
        "winner_outcome": winner_outcome,
    }
    cache[market_id] = res
    return res


def main():
    hits = load_premium_hits()
    if not hits:
        return

    # Group by (market_id, thresh) and find earliest event = first to hit
    # first_hits[(market_id, thresh)] = event_dict
    first_hits: dict[tuple[str, float], dict] = {}

    for h in hits:
        if h.get("event") != "premium_hit":
            continue

        market_id = h.get("market_id")
        thresh = h.get("thresh")
        ts = parse_ts(h.get("ts_iso"))

        if market_id is None or thresh is None or ts is None:
            continue

        key = (str(market_id), float(thresh))
        existing = first_hits.get(key)

        if existing is None:
            first_hits[key] = h
        else:
            ts_existing = parse_ts(existing.get("ts_iso"))
            if ts_existing is None or ts < ts_existing:
                first_hits[key] = h

    if not first_hits:
        print("No first-hit data found in premium_hits.jsonl.")
        return

    # Stats:
    # stats[thresh] = {
    #   "total": int,
    #   "wins": int,
    #   "up_total": int, "up_wins": int,
    #   "down_total": int, "down_wins": int,
    # }
    stats: dict[float, dict] = {}
    res_cache: dict[str, dict] = {}

    for (market_id, thresh), evt in first_hits.items():
        outcome = evt.get("outcome")
        if outcome is None:
            continue

        res = get_resolution(market_id, res_cache)
        if not res["closed"]:
            # Skip unresolved markets
            continue

        winner = res["winner_outcome"]

        s = stats.setdefault(
            float(thresh),
            {
                "total": 0,
                "wins": 0,
                "up_total": 0,
                "up_wins": 0,
                "down_total": 0,
                "down_wins": 0,
            },
        )

        s["total"] += 1
        is_win = (winner == outcome)
        if is_win:
            s["wins"] += 1

        # Per-direction stats (assuming outcomes are literally "Up"/"Down")
        label = outcome.strip().lower()
        if label == "up":
            s["up_total"] += 1
            if is_win:
                s["up_wins"] += 1
        elif label == "down":
            s["down_total"] += 1
            if is_win:
                s["down_wins"] += 1

    if not stats:
        print("No resolved markets included in stats yet.")
        return

    print("Premium hit stats (FIRST side to reach threshold):\n")
    for thresh in sorted(stats.keys()):
        s = stats[thresh]
        total = s["total"]
        wins = s["wins"]
        win_rate = (wins / total * 100.0) if total > 0 else 0.0

        up_total = s["up_total"]
        up_wins = s["up_wins"]
        up_wr = (up_wins / up_total * 100.0) if up_total > 0 else 0.0

        down_total = s["down_total"]
        down_wins = s["down_wins"]
        down_wr = (down_wins / down_total * 100.0) if down_total > 0 else 0.0

        print(f"Threshold {thresh:.2f} ({thresh*100:.0f}c):")
        print(f"  First-hit trades: {total}, wins: {wins}, win%: {win_rate:.2f}%")
        print(
            f"    Up first:   {up_wins}/{up_total} "
            f"({up_wr:.2f}% wins)  "
            f"| Down first: {down_wins}/{down_total} "
            f"({down_wr:.2f}% wins)"
        )
        print()

    print("Done.")


if __name__ == "__main__":
    main()
