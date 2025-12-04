import json
import time
from pathlib import Path
from typing import List, Dict, Any

import requests
from datetime import datetime, timezone

DATA_API_BASE = "https://data-api.polymarket.com"
DATA_DIR = Path("data")

WALLETS_FILE = DATA_DIR / "wallets.json"
WALLET_SUMMARY_FILE = DATA_DIR / "wallet_summaries.json"
WALLET_LIVE_FILE = DATA_DIR / "wallet_live.json"


def load_wallets() -> List[Dict[str, Any]]:
    """
    Load tracked wallets from data/wallets.json.

    Format:
    [
      {"label": "Whale 1", "address": "0xabc..."},
      {"label": "My Wallet", "address": "0xdef...}
    ]
    """
    if not WALLETS_FILE.exists():
        return []

    try:
        with WALLETS_FILE.open() as f:
            data = json.load(f)
    except json.JSONDecodeError:
        return []

    if not isinstance(data, list):
        return []

    wallets: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        label = item.get("label")
        address = item.get("address")
        if isinstance(label, str) and isinstance(address, str):
            wallets.append({"label": label, "address": address})
    return wallets


def _format_age(seconds: float | None) -> str:
    if seconds is None:
        return ""
    if seconds < 0:
        seconds = 0
    if seconds < 90:
        return f"{int(seconds)}s"
    minutes = int(seconds // 60)
    secs = int(seconds % 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours = minutes // 60
    minutes = minutes % 60
    return f"{hours}h {minutes:02d}m"


def fetch_recent_trades(address: str, limit: int = 5) -> List[Dict[str, Any]]:
    """
    Fetch recent trades for a given wallet address from Polymarket Data-API.

    Uses /trades?user=<address>&limit=<limit>&takerOnly=false

    Returns a list of dicts with normalized fields we care about,
    including timestamp_iso, age_seconds, age_human.
    """
    params = {
        "user": address,
        "limit": limit,
        "takerOnly": "false",
    }
    try:
        r = requests.get(f"{DATA_API_BASE}/trades", params=params, timeout=10)
        r.raise_for_status()
        raw = r.json()
    except requests.RequestException as e:
        print(f"[wallet_tracker] error fetching trades for {address}: {e}", flush=True)
        return []
    except ValueError:
        print(f"[wallet_tracker] non-JSON response for {address}", flush=True)
        return []

    if not isinstance(raw, list):
        return []

    now = datetime.now(timezone.utc)
    normalized: List[Dict[str, Any]] = []
    for t in raw:
        # The exact keys depend on Polymarket's response, so we use .get defensively.
        market_slug = t.get("marketSlug") or t.get("slug") or ""
        market_title = t.get("title") or t.get("marketQuestion") or ""
        outcome = t.get("outcome") or t.get("outcomeIndex") or ""
        side = t.get("side") or ""
        size = t.get("size") or t.get("amount") or 0
        price = t.get("price") or 0
        ts_raw = t.get("timestamp") or t.get("createdAt") or ""
        tx_hash = t.get("transactionHash") or t.get("txHash") or ""

        try:
            size_f = float(size)
        except (TypeError, ValueError):
            size_f = 0.0
        try:
            price_f = float(price)
        except (TypeError, ValueError):
            price_f = 0.0

        notional = size_f * price_f

        # Parse timestamp and compute age
        timestamp_iso = ""
        age_seconds = None
        if ts_raw not in (None, ""):
            try:
                # handle string or number
                ts_val = float(ts_raw)
                # guess ms vs s
                if ts_val > 1e12:  # ms
                    ts_val = ts_val / 1000.0
                dt = datetime.fromtimestamp(ts_val, tz=timezone.utc)
                timestamp_iso = dt.isoformat(timespec="seconds")
                age_seconds = (now - dt).total_seconds()
            except Exception:
                timestamp_iso = str(ts_raw)

        age_human = _format_age(age_seconds)

        normalized.append(
            {
                "market_slug": market_slug,
                "market_title": market_title,
                "outcome": outcome,
                "side": side,
                "size": size_f,
                "price": price_f,
                "notional": notional,
                "timestamp_raw": ts_raw,
                "timestamp_iso": timestamp_iso,
                "age_seconds": age_seconds,
                "age_human": age_human,
                "tx_hash": tx_hash,
            }
        )

    return normalized


def get_all_wallet_trades(limit_per_wallet: int = 5) -> List[Dict[str, Any]]:
    """
    For all wallets in wallets.json, return a list of:
    {
      "label": ...,
      "address": ...,
      "trades": [ ... up to limit_per_wallet ... ]
    }
    """
    wallets = load_wallets()
    result: List[Dict[str, Any]] = []
    for w in wallets:
        trades = fetch_recent_trades(w["address"], limit=limit_per_wallet)
        result.append(
            {
                "label": w["label"],
                "address": w["address"],
                "trades": trades,
            }
        )
    return result


def write_snapshots(entries: List[Dict[str, Any]]):
    """
    Write both wallet_summaries.json and wallet_live.json
    in the format the Flask app expects.
    """
    DATA_DIR.mkdir(exist_ok=True, parents=True)
    snapshot = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "wallet_trades": entries,
    }
    try:
        with WALLET_SUMMARY_FILE.open("w") as f:
            json.dump(snapshot, f, indent=2)
        with WALLET_LIVE_FILE.open("w") as f:
            json.dump(snapshot, f, indent=2)
        print(
            f"[wallet_tracker] wrote snapshot for {len(entries)} wallets",
            flush=True,
        )
    except Exception as e:
        print(f"[wallet_tracker] error writing snapshots: {e}", flush=True)


def run_loop(poll_interval: int = 15):
    """
    Main loop: every poll_interval seconds, pull latest trades and
    update the JSON files used by the web UI.
    """
    print("[wallet_tracker] starting live wallet tracker loop", flush=True)
    while True:
        try:
            entries = get_all_wallet_trades(limit_per_wallet=5)
            write_snapshots(entries)
        except Exception as e:
            print(f"[wallet_tracker] loop error: {e}", flush=True)
        time.sleep(poll_interval)


if __name__ == "__main__":
    run_loop(poll_interval=15)