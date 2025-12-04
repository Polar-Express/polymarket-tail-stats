import json
from pathlib import Path
from datetime import datetime, timezone

import requests

GAMMA_BASE = "https://gamma-api.polymarket.com"

DATA_DIR = Path("data")
HITS_FILE = DATA_DIR / "tail_hits.jsonl"
OUTCOMES_FILE = DATA_DIR / "tail_outcomes.jsonl"


def load_tail_hits_slugs():
    slugs = set()
    if not HITS_FILE.exists():
        return slugs
    with HITS_FILE.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            slug = obj.get("slug")
            if isinstance(slug, str) and slug:
                slugs.add(slug)
    return slugs


def load_existing_outcomes():
    outcomes = {}
    if not OUTCOMES_FILE.exists():
        return outcomes
    with OUTCOMES_FILE.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            slug = obj.get("slug")
            winner = obj.get("winner")
            if slug and winner:
                outcomes[slug] = obj
    return outcomes


def fetch_market_by_slug(slug: str):
    """
    Fetch market data for a given slug from Gamma.

    We use /markets?slug=<slug> and then match the slug exactly.
    """
    try:
        r = requests.get(
            f"{GAMMA_BASE}/markets",
            params={"slug": slug},
            timeout=10,
        )
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"[resolve] error fetching slug={slug}: {e}", flush=True)
        return None

    try:
        markets = r.json()
    except ValueError:
        print(f"[resolve] non-JSON response for slug={slug}", flush=True)
        return None

    if not isinstance(markets, list) or not markets:
        print(f"[resolve] no markets returned for slug={slug}", flush=True)
        return None

    for m in markets:
        m_slug = (m.get("slug") or "").lower()
        if m_slug == slug.lower():
            return m

    print(f"[resolve] no exact slug match in response for slug={slug}", flush=True)
    return None


def infer_winner_from_market(m: dict):
    """
    Try to infer the winning outcome from a market object.

    Strategy:
      - If market['closed'] is not True, we don't resolve yet.
      - Parse outcomes + outcomePrices (comma-separated strings).
      - Winner is the outcome with the highest outcomePrice.
    """
    closed = m.get("closed")
    if not closed:
        return None  # still live

    outcomes_str = m.get("outcomes", "")
    prices_str = m.get("outcomePrices", "")

    if not outcomes_str or not prices_str:
        print(f"[resolve] missing outcomes/outcomePrices for id={m.get('id')}", flush=True)
        return None

    outcomes = [s.strip() for s in outcomes_str.split(",")]
    price_parts = [s.strip() for s in prices_str.split(",")]

    if len(outcomes) != len(price_parts):
        print(f"[resolve] length mismatch outcomes/prices for id={m.get('id')}", flush=True)
        return None

    try:
        prices = [float(p) for p in price_parts]
    except ValueError:
        print(f"[resolve] bad price format for id={m.get('id')}: {prices_str}", flush=True)
        return None

    if not prices:
        return None

    max_idx = max(range(len(prices)), key=lambda i: prices[i])
    winner = outcomes[max_idx]
    return winner


def main():
    slugs = load_tail_hits_slugs()
    if not slugs:
        print("[resolve] no tail hits yet, nothing to resolve.", flush=True)
        return

    existing = load_existing_outcomes()
    unresolved_slugs = [s for s in slugs if s not in existing]

    if not unresolved_slugs:
        print("[resolve] all markets already have outcomes recorded.", flush=True)
        return

    print(f"[resolve] checking {len(unresolved_slugs)} slug(s) for resolution...", flush=True)

    with OUTCOMES_FILE.open("a") as out_f:
        for slug in unresolved_slugs:
            m = fetch_market_by_slug(slug)
            if not m:
                continue

            winner = infer_winner_from_market(m)
            if winner is None:
                # still open or could not infer
                print(f"[resolve] slug={slug} not resolved yet or winner unknown.", flush=True)
                continue

            record = {
                "slug": slug,
                "market_id": str(m.get("id")),
                "winner": winner,
                "closed": True,
                "closedTime": m.get("closedTime"),
                "resolved_at": datetime.now(timezone.utc).isoformat(),
            }
            out_f.write(json.dumps(record) + "\n")
            out_f.flush()
            print(f"[resolve] recorded outcome for slug={slug}: winner={winner}", flush=True)


if __name__ == "__main__":
    main()
