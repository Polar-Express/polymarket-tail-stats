import json
from pathlib import Path
import requests

GAMMA_BASE = "https://gamma-api.polymarket.com"
DATA_DIR = Path("data")

def load_tail_hits():
    hits = []
    path = DATA_DIR / "tail_hits.jsonl"
    if not path.exists():
        print("No tail_hits.jsonl yet  run collector.py first.")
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

def get_resolution(market_id: str, cache: dict):
    if market_id in cache:
        return cache[market_id]

    r = requests.get(f"{GAMMA_BASE}/markets/{market_id}")
    r.raise_for_status()
    m = r.json()

    # outcomes & prices come as comma-separated strings
    outcomes = m.get("outcomes", "").split(",")
    prices_str = m.get("outcomePrices", "").split(",")

    prices = []
    for p in prices_str:
        try:
            prices.append(float(p))
        except ValueError:
            prices.append(0.0)

    if not outcomes or not prices or len(outcomes) != len(prices):
        cache[market_id] = {"closed": False, "winner_outcome": None}
        return cache[market_id]

    # Rough: winner = max price
    winner_idx = max(range(len(prices)), key=lambda i: prices[i])
    winner_outcome = outcomes[winner_idx]

    res = {
        "closed": m.get("closed", False),
        "winner_outcome": winner_outcome,
    }
    cache[market_id] = res
    return res

def main():
    hits = load_tail_hits()
    if not hits:
        print("No tail hits to analyze yet.")
        return

    # stats[thresh] = {"hits": int, "wins": int}
    stats = {}
    res_cache = {}

    for h in hits:
        market_id = h.get("market_id")
        outcome   = h.get("outcome")
        thresh    = h.get("thresh")

        if market_id is None or outcome is None or thresh is None:
            continue

        res = get_resolution(market_id, res_cache)
        if not res["closed"]:
            # skip markets that haven't resolved yet
            continue

        s = stats.setdefault(thresh, {"hits": 0, "wins": 0})
        s["hits"] += 1
        if res["winner_outcome"] == outcome:
            s["wins"] += 1

    if not stats:
        print("No resolved markets in the data yet.")
        return

    print("Tail win stats (given price ever <= threshold):")
    for thresh in sorted(stats.keys()):
        s = stats[thresh]
        hits = s["hits"]
        wins = s["wins"]
        win_rate = (wins / hits * 100.0) if hits > 0 else 0.0
        print(
            f"  Threshold {thresh:.2f} (i.e. {thresh*100:.0f}c): "
            f"hits={hits}, tail_wins={wins}, tail_win_rate={win_rate:.2f}%"
        )

if __name__ == "__main__":
    main()
