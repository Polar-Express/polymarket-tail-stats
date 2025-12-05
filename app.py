#!/usr/bin/env python3
import json
import os
import uuid
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace

from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    send_from_directory,
    flash,
    abort,
)

from wallet_tracker import load_wallets, get_all_wallet_trades
from bot_engine import compute_paper_balance, _resolve_trade_result

# --------------------------------------------------------------------
# Paths / files
# --------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

TAIL_HITS_FILE = DATA_DIR / "tail_hits.jsonl"
PREMIUM_HITS_FILE = DATA_DIR / "premium_hits.jsonl"

BOT_CONFIG_FILE = DATA_DIR / "bot_config.json"
BOT_STATE_FILE = DATA_DIR / "bot_state.json"
BOT_TRADES_FILE = DATA_DIR / "bot_trades.jsonl"

WALLETS_FILE = DATA_DIR / "wallets.json"

# File vault storage
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
FILE_INDEX_FILE = DATA_DIR / "file_vault_index.json"

app = Flask(__name__)
app.secret_key = "change-me-123"  # just for flash(); can be anything


# --------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------


def _load_tail_hits(limit: int | None = None):
    """Load tail-hit events from JSONL and return newest-first list."""
    events: list[dict] = []
    if not TAIL_HITS_FILE.exists():
        return events

    try:
        with TAIL_HITS_FILE.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("event") != "tail_hit":
                    continue
                events.append(d)
    except Exception as e:
        print(f"[web] error reading tail hits: {e}", flush=True)

    # sort newest first by timestamp if present
    def _ts_key(d):
        ts = d.get("ts_iso")
        try:
            return datetime.fromisoformat(ts)
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)

    events.sort(key=_ts_key, reverse=True)

    if limit is not None:
        events = events[:limit]
    return events


def _safe_float(x, default=0.0) -> float:
    try:
        return float(x)
    except Exception:
        return default


def _parse_iso(ts: str | None):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def _save_wallets(wallets: list[dict]) -> None:
    WALLETS_FILE.parent.mkdir(exist_ok=True, parents=True)
    with WALLETS_FILE.open("w") as f:
        json.dump(wallets, f, indent=2)


# ---- file vault helpers ----


def _load_file_index() -> list[dict]:
    if not FILE_INDEX_FILE.exists():
        return []
    try:
        with FILE_INDEX_FILE.open() as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_file_index(files: list[dict]) -> None:
    try:
        with FILE_INDEX_FILE.open("w") as f:
            json.dump(files, f, indent=2)
    except Exception as e:
        print(f"[web] error saving file index: {e}", flush=True)


# --------------------------------------------------------------------
# Tail dashboard
# --------------------------------------------------------------------


@app.route("/")
def index():
    """BTC tail stats dashboard."""
    hits = _load_tail_hits(limit=None)

    # Hits by threshold
    hits_by_threshold: dict[float, int] = {}
    for h in hits:
        th = _safe_float(h.get("thresh"))
        hits_by_threshold[th] = hits_by_threshold.get(th, 0) + 1

    # sort thresholds ascending
    thresholds = sorted(hits_by_threshold.items(), key=lambda kv: kv[0])

    # for "current BTC 15m market", just pick the latest hit's slug / market
    current_market = None
    if hits:
        last = hits[0]
        current_market = {
            "market_id": last.get("market_id"),
            "slug": last.get("slug"),
            "question": last.get("question"),
            "outcome": last.get("outcome"),
        }

    # most recent N hits for right-hand table
    recent_hits = hits[:40]

    return render_template(
        "index.html",
        current_market=current_market,
        hits_by_threshold=thresholds,
        recent_hits=recent_hits,
    )


# --------------------------------------------------------------------
# Wallet tools
# --------------------------------------------------------------------


@app.route("/wallets", methods=["GET", "POST"])
def wallets_view():
    """Tracked wallets + recent trades snapshot."""
    message = None

    if request.method == "POST":
        action = request.form.get("action", "").lower()
        label = (request.form.get("label") or "").strip()
        address = (request.form.get("address") or "").strip()

        wallets = load_wallets()

        if action == "add":
            if not label or not address:
                message = "Label and address are required."
            elif len(wallets) >= 5:
                message = "Max 5 wallets allowed."
            elif any(w["address"].lower() == address.lower() for w in wallets):
                message = "That address is already being tracked."
            else:
                wallets.append({"label": label, "address": address})
                _save_wallets(wallets)
                message = f"Added wallet {label}."

        elif action == "remove":
            before = len(wallets)
            wallets = [w for w in wallets if w["address"].lower() != address.lower()]
            _save_wallets(wallets)
            removed = len(wallets) < before
            message = "Removed wallet." if removed else "Wallet not found."

    # For GET or after POST, reload wallets + trades
    wallets = load_wallets()
    wallet_trades = get_all_wallet_trades(limit_per_wallet=5)

    return render_template(
        "wallets.html",
        wallets=wallets,
        wallet_trades=wallet_trades,
        message=message,
    )


@app.route("/wallets/live")
def wallets_live():
    """Live wallet flows view (auto-refresh in template)."""
    wallet_trades = get_all_wallet_trades(limit_per_wallet=5)
    return render_template("wallets_live.html", wallet_trades=wallet_trades)


# --------------------------------------------------------------------
# File vault (upload / list / view)
# --------------------------------------------------------------------


@app.route("/files", methods=["GET"])
def file_vault():
    """Dashboard listing all uploaded files."""
    files = _load_file_index()
    files_sorted = sorted(files, key=lambda f: f.get("uploaded_at", ""), reverse=True)
    return render_template("file_vault.html", files=files_sorted)


@app.route("/files/upload", methods=["GET", "POST"])
def file_upload():
    """Upload a new file into the vault."""
    if request.method == "POST":
        f = request.files.get("file")
        if not f or f.filename == "":
            flash("No file selected.", "error")
            return redirect(url_for("file_upload"))

        file_id = uuid.uuid4().hex
        ext = Path(f.filename).suffix
        stored_name = f"{file_id}{ext}"
        save_path = UPLOAD_DIR / stored_name
        f.save(save_path)

        files = _load_file_index()
        uploaded_at = datetime.now(timezone.utc).isoformat()
        files.append(
            {
                "id": file_id,
                "orig_filename": f.filename,
                "stored_filename": stored_name,
                "uploaded_at": uploaded_at,
            }
        )
        _save_file_index(files)
        flash("File uploaded.", "success")
        return redirect(url_for("file_view", file_id=file_id))

    return render_template("file_upload.html")


@app.route("/files/view/<file_id>")
def file_view(file_id: str):
    """HTML view of a single file, good for ChatGPT."""
    files = _load_file_index()
    meta = next((f for f in files if f.get("id") == file_id), None)
    if meta is None:
        abort(404)

    file_path = UPLOAD_DIR / meta["stored_filename"]
    if not file_path.is_file():
        abort(404)

    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
        is_text = True
    except Exception:
        content = "(Unable to display file as text; use the raw link below.)"
        is_text = False

    raw_url = url_for("file_raw", file_id=file_id, _external=True)

    return render_template(
        "file_view.html",
        file=meta,
        content=content,
        is_text=is_text,
        raw_url=raw_url,
    )


@app.route("/files/raw/<file_id>")
def file_raw(file_id: str):
    """Serve the raw file contents."""
    files = _load_file_index()
    meta = next((f for f in files if f.get("id") == file_id), None)
    if meta is None:
        abort(404)

    return send_from_directory(
        UPLOAD_DIR,
        meta["stored_filename"],
        as_attachment=False,
        download_name=meta["orig_filename"],
    )


@app.route("/files/delete/<file_id>", methods=["POST"])
def file_delete(file_id: str):
    """Delete file entry + physical file."""
    files = _load_file_index()
    remaining = []
    deleted = None
    for f in files:
        if f.get("id") == file_id:
            deleted = f
        else:
            remaining.append(f)

    if deleted is None:
        flash("File not found.", "error")
        return redirect(url_for("file_vault"))

    _save_file_index(remaining)

    file_path = UPLOAD_DIR / deleted["stored_filename"]
    if file_path.is_file():
        try:
            os.remove(file_path)
        except OSError:
            pass

    flash("File deleted.", "success")
    return redirect(url_for("file_vault"))


# --------------------------------------------------------------------
# ATR bot dashboard
# --------------------------------------------------------------------


@app.route("/bot", methods=["GET", "POST"])
def bot_dashboard():
    """ATR bot dashboard: config + state + paper trades + win/loss stats."""
    # ---------- load config ----------
    default_cfg = {
        "enabled": False,
        "mode": "paper",
        "atr_band": 0.65,
        "max_entry_price": 0.85,
        "starting_balance_usd": 1000.0,
        "risk_pct": 10.0,
        "atr_lookback": 14,
    }

    if BOT_CONFIG_FILE.exists():
        try:
            with BOT_CONFIG_FILE.open() as f:
                cfg_data = json.load(f)
        except Exception:
            cfg_data = dict(default_cfg)
    else:
        cfg_data = dict(default_cfg)

    # merge defaults
    for k, v in default_cfg.items():
        cfg_data.setdefault(k, v)

    message = None

    # ---------- handle POST ----------
    if request.method == "POST":
        form = request.form
        action = form.get("action", "save").lower()

        new_cfg = dict(cfg_data)

        def _parse_float(name, fallback):
            val = form.get(name, "")
            try:
                return float(val)
            except ValueError:
                return fallback

        def _parse_int(name, fallback):
            val = form.get(name, "")
            try:
                return int(val)
            except ValueError:
                return fallback

        # Always update numeric fields on any action
        new_cfg["atr_band"] = _parse_float(
            "atr_band", cfg_data.get("atr_band", default_cfg["atr_band"])
        )
        new_cfg["max_entry_price"] = _parse_float(
            "max_entry_price",
            cfg_data.get("max_entry_price", default_cfg["max_entry_price"]),
        )
        new_cfg["starting_balance_usd"] = _parse_float(
            "starting_balance_usd",
            cfg_data.get("starting_balance_usd", default_cfg["starting_balance_usd"]),
        )
        new_cfg["risk_pct"] = _parse_float(
            "risk_pct", cfg_data.get("risk_pct", default_cfg["risk_pct"])
        )
        new_cfg["atr_lookback"] = _parse_int(
            "atr_lookback", cfg_data.get("atr_lookback", default_cfg["atr_lookback"])
        )

        # Enabled flag comes from action buttons or checkbox
        if action == "pause":
            new_cfg["enabled"] = False
            message = "Bot paused."
        elif action == "start":
            new_cfg["enabled"] = True
            message = "Bot started."
        else:
            # Save config: respect checkbox if present
            new_cfg["enabled"] = "enabled" in form
            message = "Configuration saved."

        try:
            BOT_CONFIG_FILE.parent.mkdir(exist_ok=True, parents=True)
            with BOT_CONFIG_FILE.open("w") as f:
                json.dump(new_cfg, f, indent=2)
            cfg_data = new_cfg
        except Exception as e:
            message = f"Error saving config: {e}"

    cfg = SimpleNamespace(**cfg_data)

    # ---------- load bot state ----------
    default_state = {
        "last_market_id": None,
        "last_market_slug": None,
        "last_btc_price": None,
        "last_open": None,
        "last_atr": None,
        "last_move": None,
        "last_update_ts": None,
        "last_trade_ts": None,
    }
    if BOT_STATE_FILE.exists():
        try:
            with BOT_STATE_FILE.open() as f:
                state_data = json.load(f)
        except Exception:
            state_data = dict(default_state)
    else:
        state_data = dict(default_state)

    # merge defaults
    for k, v in default_state.items():
        state_data.setdefault(k, v)

    state = SimpleNamespace(**state_data)

    # ---------- load trades & compute win/loss ----------
    trades: list[SimpleNamespace] = []

    if BOT_TRADES_FILE.exists():
        try:
            with BOT_TRADES_FILE.open() as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if d.get("event") != "paper_trade":
                        continue

                    # compute result using bot_engine's resolution logic
                    try:
                        risk_usd = float(d.get("risk_usd", 0.0))
                    except (TypeError, ValueError):
                        risk_usd = 0.0

                    won = _resolve_trade_result(d)
                    d["won"] = won

                    if won is True and risk_usd > 0:
                        d["pnl_usd"] = risk_usd
                    elif won is False and risk_usd > 0:
                        d["pnl_usd"] = -risk_usd
                    else:
                        d["pnl_usd"] = 0.0

                    trades.append(SimpleNamespace(**d))
        except Exception as e:
            print(f"[web] error reading bot_trades: {e}", flush=True)

    # newest first by timestamp
    trades.sort(key=lambda t: getattr(t, "ts_iso", ""), reverse=True)

    # ---------- build win / loss summary ----------
    def summarise(label: str, predicate):
        wins = losses = 0
        total_pnl = 0.0
        for t in trades:
            if t.won is None:
                continue
            dt = _parse_iso(getattr(t, "ts_iso", None))
            if dt is None or not predicate(dt):
                continue
            if t.won:
                wins += 1
            else:
                losses += 1
            total_pnl += getattr(t, "pnl_usd", 0.0)
        total = wins + losses
        win_rate = (wins / total * 100.0) if total > 0 else 0.0
        return SimpleNamespace(
            label=label,
            wins=wins,
            losses=losses,
            total=total,
            win_rate=win_rate,
            pnl_usd=total_pnl,
        )

    now = datetime.now(timezone.utc)
    today = now.date()
    year, week, _ = now.isocalendar()

    win_summary = [
        summarise("Today", lambda dt: dt.date() == today),
        summarise("This week", lambda dt: dt.isocalendar()[:2] == (year, week)),
        summarise("All loaded", lambda dt: True),
    ]

    # ---------- aggregate overall stats ----------
    total_wins = sum(1 for t in trades if t.won is True)
    total_losses = sum(1 for t in trades if t.won is False)
    total_settled = total_wins + total_losses
    total_pnl = sum(t.pnl_usd for t in trades)

    win_rate_overall = (total_wins / total_settled * 100.0) if total_settled > 0 else 0.0

    # current paper balance from bot_engine logic
    paper_balance = compute_paper_balance(cfg.starting_balance_usd)
    net_pnl_from_balance = paper_balance - cfg.starting_balance_usd

    return render_template(
        "bot_dashboard.html",
        cfg=cfg,
        state=state,
        trades=trades,
        win_summary=win_summary,
        message=message,
        total_trades=total_settled,
        total_wins=total_wins,
        total_losses=total_losses,
        win_rate_overall=win_rate_overall,
        total_pnl=total_pnl,
        paper_balance=paper_balance,
        net_pnl_from_balance=net_pnl_from_balance,
    )


@app.route("/premium")
def premium_dashboard():
    """Show stats from premium_hits.jsonl (80/85/90c etc)."""
    hits = []
    if PREMIUM_HITS_FILE.exists():
        try:
            with PREMIUM_HITS_FILE.open() as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if d.get("event") != "premium_hit":
                        continue
                    hits.append(d)
        except Exception as e:
            print(f"[web] error reading premium_hits.jsonl: {e}", flush=True)

    from datetime import datetime, timezone
    from collections import defaultdict
    from types import SimpleNamespace

    def _ts(d):
        ts = d.get("ts_iso")
        try:
            return datetime.fromisoformat(ts)
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)

    hits.sort(key=_ts, reverse=True)

    agg = defaultdict(lambda: {"total": 0, "up": 0, "down": 0})
    market_ids = set()

    for h in hits:
        try:
            t = float(h.get("thresh", 0.0))
        except Exception:
            t = 0.0
        out = h.get("outcome")
        market_ids.add(h.get("market_id"))
        agg[t]["total"] += 1
        if out == "Up":
            agg[t]["up"] += 1
        elif out == "Down":
            agg[t]["down"] += 1

    thresh_rows = []
    for t in sorted(agg.keys()):
        row = agg[t]
        tot = row["total"]
        up = row["up"]
        dn = row["down"]
        up_pct = (up / tot * 100.0) if tot else 0.0
        dn_pct = (dn / tot * 100.0) if tot else 0.0
        thresh_rows.append(
            SimpleNamespace(
                thresh=t,
                total=tot,
                up=up,
                down=dn,
                up_pct=up_pct,
                dn_pct=dn_pct,
            )
        )

    recent_hits = []
    for d in hits[:60]:
        ts = d.get("ts_iso")
        from datetime import datetime
        try:
            dt = datetime.fromisoformat(ts)
            ts_short = dt.strftime("%m-%d %H:%M")
        except Exception:
            ts_short = ts or ""
        try:
            th = float(d.get("thresh", 0.0))
        except Exception:
            th = 0.0
        try:
            hp = float(d.get("hit_price", 0.0))
        except Exception:
            hp = 0.0

        recent_hits.append(
            SimpleNamespace(
                ts_short=ts_short,
                slug=d.get("slug"),
                outcome=d.get("outcome"),
                thresh=th,
                hit_price=hp,
                market_id=d.get("market_id"),
            )
        )

    return render_template(
        "premium.html",
        thresh_rows=thresh_rows,
        total_hits=len(hits),
        unique_markets=len(market_ids),
        recent_hits=recent_hits,
    )


# --------------------------------------------------------------------
# Main
# --------------------------------------------------------------------

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)