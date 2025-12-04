import time
import json
from pathlib import Path
from datetime import datetime, timezone, timedelta

import requests

from collector import discover_btc_15m_markets, get_best_price, DATA_DIR

BOT_CONFIG_FILE = DATA_DIR / "bot_config.json"
BOT_TRADES_FILE = DATA_DIR / "bot_trades.jsonl"
BOT_STATE_FILE = DATA_DIR / "bot_state.json"

# Cache of {bucket_start_ts: close_price or None} so we don't refetch candles each loop
BUCKET_CLOSE_CACHE: dict[int, float | None] = {}

# --------------------------------------------------------------------------
# Config helpers
# --------------------------------------------------------------------------

DEFAULT_CONFIG = {
    "enabled": False,            # start disabled
    "mode": "paper",             # paper only for now
    "atr_band": 0.65,            # e.g. 0.65 ATR
    "max_entry_price": 0.85,     # in dollars, e.g. 0.85 = 85c
    "starting_balance_usd": 1000.0,
    "risk_pct": 10.0,            # % of current paper balance
    "atr_lookback": 14,
}


def load_bot_config() -> dict:
    cfg: dict = {}
    if BOT_CONFIG_FILE.exists():
        try:
            with BOT_CONFIG_FILE.open() as f:
                cfg = json.load(f)
        except json.JSONDecodeError:
            print("[bot] bot_config.json malformed, using defaults", flush=True)

    merged = dict(DEFAULT_CONFIG)
    for k, v in cfg.items():
        if k in merged:
            merged[k] = v
    return merged


def ensure_default_config() -> None:
    if not BOT_CONFIG_FILE.exists():
        BOT_CONFIG_FILE.parent.mkdir(exist_ok=True)
        with BOT_CONFIG_FILE.open("w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        print("[bot] wrote default bot_config.json", flush=True)


def save_state(state: dict) -> None:
    BOT_STATE_FILE.parent.mkdir(exist_ok=True)
    with BOT_STATE_FILE.open("w") as f:
        json.dump(state, f, indent=2)


def load_state() -> dict:
    if BOT_STATE_FILE.exists():
        try:
            with BOT_STATE_FILE.open() as f:
                return json.load(f)
        except json.JSONDecodeError:
            pass
    return {
        "last_market_id": None,
        "last_trade_ts": None,
    }


def log_bot_trade(event: dict) -> None:
    event["ts_iso"] = datetime.now(timezone.utc).isoformat()
    BOT_TRADES_FILE.parent.mkdir(exist_ok=True)
    with BOT_TRADES_FILE.open("a") as f:
        f.write(json.dumps(event) + "\n")


# --------------------------------------------------------------------------
# Market data helpers
# --------------------------------------------------------------------------


def get_btc_ticker():
    """
    Use Coinbase Exchange public ticker for BTC-USD.
    """
    url = "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
    try:
        r = requests.get(url, timeout=5)
        r.raise_for_status()
        data = r.json()
        price = float(data["price"])
        ts = data.get("time")
        return price, ts
    except Exception as e:
        print(f"[bot] ticker error: {e}", flush=True)
        return None, None


def get_btc_atr_15m(period: int = 14):
    """
    15m ATR using Coinbase candles.
    Returns (atr_value, current_15m_open, bucket_start_ts) or (None, None, None) on error.

    GET /products/BTC-USD/candles?granularity=900&start=...&end=...
    Response items: [ time, low, high, open, close, volume ]
    """
    end = datetime.now(timezone.utc)
    start = end - timedelta(minutes=(period + 2) * 15)

    params = {
        "granularity": 900,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    url = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
    try:
        r = requests.get(url, params=params, timeout=8)
        r.raise_for_status()
        candles = r.json()
    except Exception as e:
        print(f"[bot] ATR candle error: {e}", flush=True)
        return None, None, None

    if not isinstance(candles, list) or len(candles) < period + 2:
        print(f"[bot] ATR not enough candles: got {len(candles)}", flush=True)
        return None, None, None

    # Each candle: [ time, low, high, open, close, volume ]
    candles.sort(key=lambda c: c[0])

    # Last candle = current 15m bucket; we want its open and its bucket start time
    current_candle = candles[-1]
    bucket_start_ts = int(current_candle[0])
    current_open = float(current_candle[3])

    # Use the previous `period` completed candles to compute ATR (Wilder-style TR)
    completed = candles[-(period + 1):-1]
    if len(completed) < period:
        print("[bot] ATR: fewer than period completed candles", flush=True)
        return None, None, None

    trs = []
    prev_close = float(completed[0][4])
    for bucket in completed[1:]:
        _, low, high, open_, close, _ = bucket
        low = float(low)
        high = float(high)
        close = float(close)
        tr = max(
            high - low,
            abs(high - prev_close),
            abs(low - prev_close),
        )
        trs.append(tr)
        prev_close = close

    if not trs:
        return None, None, None

    atr = sum(trs) / len(trs)
    return atr, current_open, bucket_start_ts


def get_bucket_close_price(bucket_start_ts: int) -> float | None:
    """
    Get the FINAL close price for a 15m bucket starting at bucket_start_ts (Unix, UTC).

    - If the bucket has not finished yet, return None (trade still pending).
    - Uses Coinbase 15m candles, with a small cache to avoid refetching.
    """
    try:
        bucket_start_ts = int(bucket_start_ts)
    except (TypeError, ValueError):
        return None

    # If the bucket isn't finished yet, we can't know the result.
    now_ts = datetime.now(timezone.utc).timestamp()
    bucket_end_ts = bucket_start_ts + 900  # 15 minutes
    if now_ts < bucket_end_ts:
        return None

    if bucket_start_ts in BUCKET_CLOSE_CACHE:
        return BUCKET_CLOSE_CACHE[bucket_start_ts]

    start = datetime.fromtimestamp(bucket_start_ts, tz=timezone.utc)
    end = start + timedelta(minutes=15)

    params = {
        "granularity": 900,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    url = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
    try:
        r = requests.get(url, params=params, timeout=8)
        r.raise_for_status()
        candles = r.json()
    except Exception as e:
        print(f"[bot] close candle error: {e}", flush=True)
        BUCKET_CLOSE_CACHE[bucket_start_ts] = None
        return None

    if not isinstance(candles, list) or not candles:
        BUCKET_CLOSE_CACHE[bucket_start_ts] = None
        return None

    # Find the candle for this bucket (time == bucket_start_ts)
    close_price = None
    for c in candles:
        try:
            if int(c[0]) == bucket_start_ts:
                close_price = float(c[4])  # close
                break
        except (TypeError, ValueError, IndexError):
            continue

    # Fallback: if we didn't find an exact match but have candles, use the last one.
    if close_price is None:
        try:
            close_price = float(candles[-1][4])
        except (TypeError, ValueError, IndexError):
            close_price = None

    BUCKET_CLOSE_CACHE[bucket_start_ts] = close_price
    return close_price


# --------------------------------------------------------------------------
# Paper balance / result resolution
# --------------------------------------------------------------------------


def _resolve_trade_result(ev: dict) -> bool | None:
    """
    Determine if a trade WON, LOST or is still PENDING.

    Uses:
      - side: "Up" / "Down"
      - current_open: bucket open price at trade time
      - bucket_start_ts: Unix start of the 15m bucket

    Returns:
      True  -> trade won
      False -> trade lost
      None  -> still pending / cannot resolve
    """
    side = (ev.get("side") or "").lower()
    try:
        open_price = float(ev.get("current_open", 0.0))
    except (TypeError, ValueError):
        return None

    try:
        bucket_start_ts = int(ev.get("bucket_start_ts"))
    except (TypeError, ValueError):
        # Old trades before we started logging bucket timestamps – treat as unresolved
        return None

    if open_price <= 0:
        return None

    close_price = get_bucket_close_price(bucket_start_ts)
    if close_price is None:
        # Candle not finished yet or error; treat as pending
        return None

    if side == "up":
        return close_price > open_price
    elif side == "down":
        return close_price < open_price
    else:
        return None


def compute_paper_balance(starting_balance: float) -> float:
    """
    Rebuild current paper balance from bot_trades.jsonl.

    Only trades whose 15m bucket has COMPLETED are counted.
    Pending trades are ignored for balance / stats.
    """
    balance = float(starting_balance)
    if not BOT_TRADES_FILE.exists():
        return balance

    try:
        with BOT_TRADES_FILE.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("event") != "paper_trade":
                    continue

                try:
                    risk_usd = float(ev.get("risk_usd", 0.0))
                except (TypeError, ValueError):
                    continue

                if risk_usd <= 0:
                    continue

                won = _resolve_trade_result(ev)
                if won is None:
                    # unresolved / pending
                    continue

                if won:
                    balance += risk_usd
                else:
                    balance -= risk_usd
    except Exception as e:
        print(f"[bot] error recomputing paper balance: {e}", flush=True)

    return balance


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------


def run_bot_loop():
    ensure_default_config()
    state = load_state()
    traded_markets = set()  # market_ids we've already traded (one trade per 15m)

    print("[bot] starting paper-trading loop", flush=True)

    while True:
        cfg = load_bot_config()
        if not cfg.get("enabled", False):
            print("[bot] disabled (enabled=false), sleeping 5s", flush=True)
            time.sleep(5)
            continue

        atr_band = float(cfg.get("atr_band", 0.65))
        atr_lookback = int(cfg.get("atr_lookback", 14))
        max_price = float(cfg.get("max_entry_price", 0.99))
        starting_balance = float(cfg.get("starting_balance_usd", 1000.0))
        risk_pct = float(cfg.get("risk_pct", 0.0))

        # derive current paper balance and per-trade risk
        paper_balance = compute_paper_balance(starting_balance)
        if risk_pct <= 0:
            print(
                f"[bot] risk_pct={risk_pct:.2f}% <= 0; trading disabled by config, sleeping 5s",
                flush=True,
            )
            time.sleep(5)
            continue

        risk_usd = paper_balance * (risk_pct / 100.0)
        print(
            f"[bot] paper_balance={paper_balance:.2f} risk_pct={risk_pct:.2f}% -> risk_usd={risk_usd:.2f}",
            flush=True,
        )

        # 1) discover current BTC 15m market on Polymarket
        try:
            markets = discover_btc_15m_markets()
        except Exception as e:
            print(f"[bot] discover error: {e}", flush=True)
            time.sleep(5)
            continue

        if not markets:
            print("[bot] no BTC 15m markets found, sleeping 5s", flush=True)
            time.sleep(5)
            continue

        # We track a single current market
        market_id, info = list(markets.items())[0]
        slug = info.get("slug", "")
        question = info.get("question", "")

        # 2) get BTC price + ATR + bucket start time
        btc_price, ticker_ts = get_btc_ticker()
        if btc_price is None:
            time.sleep(5)
            continue

        atr, current_open, bucket_start_ts = get_btc_atr_15m(period=atr_lookback)
        if atr is None or atr <= 0 or bucket_start_ts is None:
            time.sleep(5)
            continue

        move = (btc_price - current_open) / atr

        print(
            f"[bot] market={market_id} slug={slug} "
            f"btc={btc_price:.2f} open={current_open:.2f} ATR={atr:.2f} move={move:.2f}",
            flush=True,
        )

        # update lightweight runtime state for the Flask dashboard
        state.update(
            {
                "last_market_id": market_id,
                "last_market_slug": slug,
                "last_btc_price": btc_price,
                "last_open": current_open,
                "last_atr": atr,
                "last_move": move,
                "bucket_start_ts": bucket_start_ts,
                "bucket_end_ts": bucket_start_ts + 900,
                "last_update_ts": datetime.now(timezone.utc).isoformat(),
            }
        )
        save_state(state)

        # 3) symmetric ATR band: whichever side hits first
        if abs(move) < atr_band:
            time.sleep(5)
            continue

        side = "Up" if move > 0 else "Down"
        print(
            f"[bot] ATR band hit: side={side} band={atr_band:.2f} move={move:.2f}",
            flush=True,
        )

        # Only one trade per market
        if market_id in traded_markets:
            time.sleep(5)
            continue

        # 4) find token for chosen side and check Polymarket price
        token_id = None
        for tid, label in info["tokens"]:
            if label.lower() == side.lower():
                token_id = tid
                break

        if token_id is None:
            print(f"[bot] could not find token for side={side}", flush=True)
            time.sleep(5)
            continue

        best_price = get_best_price(token_id)
        if best_price is None:
            print("[bot] no best_price from CLOB", flush=True)
            time.sleep(5)
            continue

        print(
            f"[bot] side={side} best_price={best_price:.4f} max_entry={max_price:.4f}",
            flush=True,
        )

        if best_price > max_price:
            # ATR band hit, but price too expensive; skip this poll.
            time.sleep(5)
            continue

        traded_markets.add(market_id)
        state["last_trade_ts"] = datetime.now(timezone.utc).isoformat()
        save_state(state)

        size = risk_usd / best_price if best_price > 0 else 0.0

        event = {
            "event": "paper_trade",
            "market_id": market_id,
            "slug": slug,
            "question": question,
            "side": side,
            "token_id": token_id,
            "entry_price": best_price,
            "btc_price": btc_price,
            "atr": atr,
            "current_open": current_open,
            "atr_band": atr_band,
            "atr_move": move,  # move at entry (for debugging)
            "risk_usd": risk_usd,
            "size_contracts": size,
            "ticker_ts": ticker_ts,
            "bucket_start_ts": bucket_start_ts,
            "bucket_end_ts": bucket_start_ts + 900,
            "mode": cfg.get("mode", "paper"),
        }
        print(f"[bot] PAPER TRADE: {event}", flush=True)
        log_bot_trade(event)

        time.sleep(5)


if __name__ == "__main__":
    run_bot_loop()
