import time
import requests
import json
import ast
from pathlib import Path
from datetime import datetime, timezone

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE  = "https://clob.polymarket.com"

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)


def parse_gamma_list(raw):
    """
    Gamma returns clobTokenIds/outcomes either as a JSON list
    or as a string like "['Up','Down']". Normalize to a plain Python list.
    """
    if isinstance(raw, list):
        return raw
    if raw is None:
        return []
    s = str(raw).strip()
    if not s:
        return []
    try:
        val = ast.literal_eval(s)
        if isinstance(val, list):
            return val
    except Exception:
        pass
    # Fallback: comma-split and strip quotes/brackets
    return [x.strip().strip("'\"[]") for x in s.split(",") if x.strip()]


def current_btc_15m_slug():
    """
    Compute the slug for the *current* 15-minute BTC window.

    Slug is btc-updown-15m-<unix_start_time>, where unix_start_time
    is the start of the 15-minute block in UTC.
    """
    now_ts = int(datetime.now(timezone.utc).timestamp())
    start_ts = now_ts - (now_ts % 900)  # round down to 15m block
    slug = f"btc-updown-15m-{start_ts}"
    return slug, start_ts


def discover_btc_15m_markets(max_pages: int = 5, page_size: int = 200):
    """
    Try very hard to return the *current* BTC 15m market:

      1) Compute the current 15m slug from time and ask Gamma
         specifically for that slug (no closed filter).
      2) If that fails, fall back to scanning open markets and
         pick the earliest btc-updown-15m we see (future one).
    """
    # --- 1: direct slug lookup for the current 15m window ---
    slug, start_ts = current_btc_15m_slug()
    print(f"[discover] trying slug-based lookup for {slug}", flush=True)

    try:
        r = requests.get(
            f"{GAMMA_BASE}/markets",
            params={"slug": slug},
            timeout=10,
        )
        r.raise_for_status()
        markets = r.json()
    except requests.RequestException as e:
        print(f"[discover] slug lookup error: {e}", flush=True)
        markets = []

    if markets:
        # Gamma might return a list; keep the one whose slug matches exactly
        for m in markets:
            m_slug = (m.get("slug") or "").lower()
            if m_slug == slug.lower():
                token_ids_raw = m.get("clobTokenIds", "")
                outcomes_raw  = m.get("outcomes", "")
                token_ids = parse_gamma_list(token_ids_raw)
                outcomes  = parse_gamma_list(outcomes_raw)
                if len(token_ids) == len(outcomes) and token_ids:
                    market_id = str(m["id"])
                    print(f"[discover] picked CURRENT market by slug: {market_id} slug={m_slug}", flush=True)
                    return {
                        market_id: {
                            "slug": m.get("slug", ""),
                            "question": m.get("question") or "",
                            "tokens": list(zip(token_ids, outcomes)),
                        }
                    }

    # --- 2: fallback: scan open markets and pick earliest btc 15m ---
    print("[discover] slug lookup failed, falling back to open-market scan", flush=True)
    all_markets = {}

    for page in range(max_pages):
        params = {
            "limit": page_size,
            "closed": "false",
            "order": "id",
            "ascending": "false",
            "offset": page * page_size,
        }
        try:
            r = requests.get(f"{GAMMA_BASE}/markets", params=params, timeout=10)
            r.raise_for_status()
        except requests.RequestException as e:
            print(f"[discover] page {page} request error: {e}", flush=True)
            break

        page_markets = r.json()
        if not page_markets:
            break

        for m in page_markets:
            m_slug = (m.get("slug") or "").lower()
            question = m.get("question") or ""
            if "btc-updown-15m" not in m_slug:
                continue

            token_ids_raw = m.get("clobTokenIds", "")
            outcomes_raw  = m.get("outcomes", "")
            token_ids = parse_gamma_list(token_ids_raw)
            outcomes  = parse_gamma_list(outcomes_raw)
            if len(token_ids) != len(outcomes) or not token_ids:
                continue

            all_markets[str(m["id"])] = {
                "slug": m.get("slug", ""),
                "question": question,
                "tokens": list(zip(token_ids, outcomes)),
            }

    if not all_markets:
        return {}

    def slug_ts(info):
        s = info.get("slug") or ""
        try:
            return int(s.rsplit("-", 1)[-1])
        except ValueError:
            return 0

    items = sorted(all_markets.items(), key=lambda kv: slug_ts(kv[1]))
    current_id, current_info = items[0]
    print(f"[discover] picked fallback earliest market: {current_id} slug={current_info.get('slug')}", flush=True)
    return {current_id: current_info}


def get_best_price(token_id: str) -> float | None:
    """
    Get best price for BUY side (what you'd pay to buy this outcome).

    Polymarket price API returns a string like "0.0512" (dollars, 0-1).
    We compare to thresholds 0.01, 0.02, 0.03 (i.e. 1c, 2c, 3c).
    """
    params = {"token_id": token_id, "side": "BUY"}
    try:
        r = requests.get(f"{CLOB_BASE}/price", params=params, timeout=5)
    except requests.RequestException:
        return None
    if r.status_code != 200:
        return None
    price_str = r.json().get("price")
    if price_str is None:
        return None
    try:
        return float(price_str)
    except ValueError:
        return None


def log_event(event: dict):
    """Append a JSON line to data/tail_hits.jsonl."""
    event["ts_iso"] = datetime.now(timezone.utc).isoformat()
    out_path = DATA_DIR / "tail_hits.jsonl"
    with out_path.open("a") as f:
        f.write(json.dumps(event) + "\n")


def main_loop():
    # Remember which (market, token, threshold) already had a tail hit
    seen_hits = {}

    while True:
        try:
            markets = discover_btc_15m_markets()
        except Exception as e:
            print(f"[discover] error: {e}", flush=True)
            time.sleep(3)
            continue

        print(f"[discover] tracking {len(markets)} BTC 15m market(s).", flush=True)

        for market_id, info in markets.items():
            slug = info.get("slug", "")
            question = info.get("question", "")

            for token_id, outcome_label in info["tokens"]:
                best_price = get_best_price(token_id)
                if best_price is None:
                    continue

                # DEBUG: log EVERY best price so we can compare to what you see on the site
                print(
                    f"[price] slug={slug} outcome={outcome_label} price={best_price:.4f}",
                    flush=True,
                )

                # thresholds in DOLLARS: 0.01 = 1c, 0.02 = 2c, 0.03 = 3c
                for thresh in (0.01, 0.02, 0.03):
                    key = (market_id, token_id, thresh)
                    if best_price <= thresh and not seen_hits.get(key, False):
                        seen_hits[key] = True
                        msg = (
                            f"tail hit: market={market_id} slug={slug} "
                            f"outcome='{outcome_label}' "
                            f"thresh={thresh:.2f} price={best_price:.4f}"
                        )
                        print(msg, flush=True)
                        log_event(
                            {
                                "event": "tail_hit",
                                "market_id": market_id,
                                "slug": slug,
                                "question": question,
                                "token_id": token_id,
                                "outcome": outcome_label,
                                "thresh": thresh,
                                "hit_price": best_price,
                            }
                        )

        time.sleep(3)  # poll every 3 seconds


if __name__ == "__main__":
    main_loop()