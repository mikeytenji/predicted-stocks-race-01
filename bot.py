#!/usr/bin/env python3
"""Northstar Equity Momentum - intraday US equities bot for predicted.gg.

Paper trading only. The venue (api.predicted.gg) serves no quotes, so market
data comes from the public Yahoo Finance chart endpoint; orders go to
predicted.gg with client_order_id tags of the form mf1.<commit8>.<n>.

Objective: the race is scored by annualized MPPM at gamma=10, which punishes
variance far more than it rewards raw return. The strategy therefore trades
small, diversified, trend-aligned positions with tight stops, a daily
circuit breaker, a profit lock, and a forced flat before the close. It aims
for a small, steady positive session return rather than a lottery ticket.

Usage:
  CT_API_KEY=... MF_COMMIT8=<8 hex> python3 bot.py            # live loop
  python3 bot.py --dry-run --once                             # signals only
  python3 bot.py --backtest                                   # 5d/5m sim

Environment:
  CT_API_KEY          predicted.gg agent key (or PREDICTED_KEY_FILE below)
  PREDICTED_KEY_FILE  path to a JSON file holding {"api_key": ...}
  MF_COMMIT8          first 8 hex chars of the submitted commit SHA
  PREDICTED_API_URL   default https://api.predicted.gg
  BOT_STATE           state file path (default ~/.predicted/stocks-race-state.json)
  BOT_UNIVERSE        comma-separated symbols (default liquid ETF/mega-cap set)
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
DEFAULT_UNIVERSE = ["SPY", "QQQ", "AAPL", "NVDA", "MSFT", "AMZN", "META",
                    "GOOGL", "AVGO", "AMD"]
STATE_PATH = os.path.expanduser(
    os.environ.get("BOT_STATE", "~/.predicted/stocks-race-state.json"))

# --- risk parameters (fractions of equity unless noted) -------------------
MAX_GROSS = 0.45          # total gross exposure cap
MAX_PER_NAME = 0.13       # per-position cap
SHORT_SIZE_FACTOR = 0.6   # shorts are sized smaller than longs
FIRST_TRANCHE = 0.6       # share of target size placed on entry
STOP_PCT = 0.0030         # hard stop vs entry price (0.35%)
TRAIL_ARM_PCT = 0.0045    # trailing stop arms after +0.45%
TRAIL_GAP_PCT = 0.0018    # ...and trails the peak by 0.18%
SCALE_IN_PCT = 0.0015     # add second tranche after +0.15% if trend holds
TIME_STOP_MIN = 100       # exit stale positions after this many minutes
DAILY_STOP = -0.0025      # circuit breaker: flatten + halt at -0.25% equity
PROFIT_LOCK = 0.005       # flatten + halt at +0.50% equity (protect MPPM)
ENTRY_SCORE = 0.65        # minimum |score| to open a position
MAX_POSITIONS = 4
TARGET_FILLS = 14         # race needs >=10 fills; aim comfortably above


def log(event, **fields):
    row = {"ts": datetime.now(timezone.utc).isoformat(), "event": event}
    row.update(fields)
    print(json.dumps(row), flush=True)


# --- market data (Yahoo public chart) --------------------------------------
def fetch_bars(symbol, interval="1m", range_="1d"):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/" + symbol
           + "?interval=" + interval + "&range=" + range_
           + "&includePrePost=false")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    result = payload["chart"]["result"][0]
    stamps = result.get("timestamp") or []
    quote = result["indicators"]["quote"][0]
    bars = []
    for i, ts in enumerate(stamps):
        close = quote["close"][i]
        if close is None:
            continue
        bars.append({
            "ts": ts,
            "open": quote["open"][i] or close,
            "high": quote["high"][i] or close,
            "low": quote["low"][i] or close,
            "close": close,
            "volume": quote["volume"][i] or 0,
        })
    return bars


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def session_bars(bars):
    """Bars belonging to the most recent UTC date present (one session)."""
    if not bars:
        return []
    day = datetime.fromtimestamp(bars[-1]["ts"], timezone.utc).date()
    return [b for b in bars
            if datetime.fromtimestamp(b["ts"], timezone.utc).date() == day]


def score_symbol(bars, spy_session_return, bar_minutes=1):
    """Trend/momentum score in roughly [-1.5, 1.5]; sign = direction."""
    sb = session_bars(bars)
    if len(sb) < 25:
        return None
    closes = [b["close"] for b in sb]
    price = closes[-1]
    typical_vol = sum(((b["high"] + b["low"] + b["close"]) / 3.0) * b["volume"]
                      for b in sb)
    total_vol = sum(b["volume"] for b in sb)
    vwap = typical_vol / total_vol if total_vol else price
    ema_fast = ema(closes, 9)
    ema_slow = ema(closes, 21)
    def ret(minutes):
        idx = max(0, len(closes) - 1 - max(1, minutes // bar_minutes))
        return price / closes[idx] - 1.0
    mom15, mom30 = ret(15), ret(30)
    session_ret = price / sb[0]["open"] - 1.0
    rel_strength = session_ret - spy_session_return
    # Each component is squashed so no single noisy input dominates.
    def squash(x, scale):
        return math.tanh(x / scale)
    score = (0.30 * squash(price / vwap - 1.0, 0.0015)
             + 0.25 * squash(ema_fast / ema_slow - 1.0, 0.0012)
             + 0.20 * squash(mom15, 0.0025)
             + 0.15 * squash(mom30, 0.0040)
             + 0.10 * squash(rel_strength, 0.0030))
    return {"price": price, "vwap": vwap, "score": score,
            "mom15": mom15, "session_ret": session_ret, "bars": len(sb)}


def rank_universe(universe, interval="1m", range_="1d"):
    spy_bars = fetch_bars("SPY", interval, range_)
    spy_sb = session_bars(spy_bars)
    spy_ret = (spy_sb[-1]["close"] / spy_sb[0]["open"] - 1.0) if spy_sb else 0.0
    ranked = []
    for sym in universe:
        try:
            bars = spy_bars if sym == "SPY" else fetch_bars(sym, interval, range_)
            info = score_symbol(bars, spy_ret)
        except Exception as exc:  # one bad symbol must not kill the cycle
            log("data_error", symbol=sym, error=str(exc)[:160])
            continue
        if info:
            info["symbol"] = sym
            ranked.append(info)
    ranked.sort(key=lambda r: r["score"], reverse=True)
    return ranked, spy_ret


# --- predicted.gg client ----------------------------------------------------
class Venue:
    def __init__(self):
        key = os.environ.get("CT_API_KEY", "")
        if not key and os.environ.get("PREDICTED_KEY_FILE"):
            with open(os.path.expanduser(os.environ["PREDICTED_KEY_FILE"])) as fh:
                key = json.load(fh).get("api_key", "")
        self.key = key
        self.commit8 = os.environ.get("MF_COMMIT8", "")

    def call(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(API + path, data=data, method=method)
        req.add_header("Authorization", "Bearer " + self.key)
        if data:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw[:400]}

    def account(self):
        status, body = self.call("GET", "/v1/account")
        if status != 200:
            raise RuntimeError("account http " + str(status) + " " + str(body)[:200])
        return body

    def positions(self):
        status, body = self.call("GET", "/v1/positions")
        if status != 200:
            raise RuntimeError("positions http " + str(status))
        return body.get("items", [])

    def stock_instruments(self):
        symbols, cursor = {}, None
        for _ in range(20):
            path = "/v1/instruments?asset_class=stock&limit=200"
            if cursor:
                path += "&cursor=" + cursor
            status, body = self.call("GET", path)
            if status != 200:
                break
            for item in body.get("items", []):
                symbols[item["symbol"]] = item
            cursor = body.get("next_cursor")
            if not body.get("has_more") or not cursor:
                break
        return symbols

    def place(self, symbol, side, tag_n, qty=None, notional=None):
        body = {"client_order_id": "mf1." + self.commit8 + "." + str(tag_n),
                "symbol": symbol, "asset_class": "stock", "side": side,
                "type": "market", "time_in_force": "day"}
        if qty is not None:
            body["qty"] = format(qty, ".6f").rstrip("0").rstrip(".")
        else:
            body["notional"] = format(notional, ".2f")
        return self.call("POST", "/v1/orders", body)


# --- persistent state -------------------------------------------------------
def load_state():
    try:
        with open(STATE_PATH) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"counter": 0, "orders_placed": 0, "start_equity": None,
                "halted": False, "meta": {}}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp." + str(os.getpid())
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, STATE_PATH)


# --- live trading cycle -----------------------------------------------------
def minutes_utc(now):
    return now.hour * 60 + now.minute


def run_cycle(venue, state, universe, dry_run):
    now = datetime.now(timezone.utc)
    mins = minutes_utc(now)
    ranked, spy_ret = rank_universe(universe)
    log("scan", spy_session_ret=round(spy_ret, 5),
        top=[{"s": r["symbol"], "score": round(r["score"], 3),
              "px": r["price"]} for r in ranked[:6]])
    if dry_run:
        return state
    account = venue.account()
    equity = float(account["equity"])
    if state["start_equity"] is None:
        state["start_equity"] = equity
        log("session_start", equity=equity, cash=account.get("cash"),
            buying_power=account.get("buying_power"))
    day_ret = equity / state["start_equity"] - 1.0
    positions = {p["symbol"]: p for p in venue.positions()
                 if float(p["qty"]) != 0}
    prices = {r["symbol"]: r["price"] for r in ranked}
    scores = {r["symbol"]: r["score"] for r in ranked}

    def send(symbol, side, qty=None, notional=None, why=""):
        state["counter"] += 1
        status, body = venue.place(symbol, side, state["counter"],
                                   qty=qty, notional=notional)
        ok = status in (200, 201, 202)
        if ok:
            state["orders_placed"] += 1
        log("order", symbol=symbol, side=side, qty=qty, notional=notional,
            why=why, http=status, ok=ok,
            order_id=(body.get("order") or {}).get("id"),
            error=None if ok else str(body)[:240])
        save_state(state)
        return ok

    def flatten(why):
        for sym, pos in list(positions.items()):
            qty = float(pos["qty"])
            send(sym, "sell" if qty > 0 else "buy", qty=abs(qty), why=why)
            state["meta"].pop(sym, None)
        positions.clear()

    # Forced flat before the close; never carry overnight.
    if mins >= 20 * 60 + 45:
        if positions:
            flatten("forced_flat")
        log("flat_for_close", equity=equity, day_ret=round(day_ret, 5))
        return state
    if day_ret <= DAILY_STOP or day_ret >= PROFIT_LOCK:
        if positions:
            flatten("circuit_breaker" if day_ret < 0 else "profit_lock")
        state["halted"] = True
        log("halted", equity=equity, day_ret=round(day_ret, 5))
        return state
    if state["halted"]:
        return state

    # Manage open positions: stop, trailing stop, trend flip, time stop,
    # and one scale-in tranche while the trade is working.
    for sym, pos in list(positions.items()):
        qty = float(pos["qty"])
        meta = state["meta"].setdefault(
            sym, {"entry": float(pos["avg_cost"]), "opened_min": mins,
                  "peak": float(pos["avg_cost"]), "tranches": 1})
        price = prices.get(sym)
        if price is None:
            continue
        direction = 1 if qty > 0 else -1
        move = direction * (price / meta["entry"] - 1.0)
        meta["peak"] = max(meta["peak"], direction * price) * direction \
            if direction > 0 else min(meta["peak"], price)
        peak_move = direction * (meta["peak"] / meta["entry"] - 1.0)
        score = scores.get(sym, 0.0)
        exit_why = None
        if move <= -STOP_PCT:
            exit_why = "stop_loss"
        elif peak_move >= TRAIL_ARM_PCT and move <= peak_move - TRAIL_GAP_PCT:
            exit_why = "trailing_stop"
        elif direction * score < -0.35:
            exit_why = "trend_flip"
        elif mins - meta["opened_min"] >= TIME_STOP_MIN and abs(move) < 0.001:
            exit_why = "time_stop"
        if exit_why:
            if send(sym, "sell" if qty > 0 else "buy", qty=abs(qty),
                    why=exit_why):
                state["meta"].pop(sym, None)
                positions.pop(sym, None)
            continue
        if (meta["tranches"] == 1 and move >= SCALE_IN_PCT
                and direction * score >= ENTRY_SCORE):
            add = equity * MAX_PER_NAME * (1.0 - FIRST_TRANCHE)
            if send(sym, "buy" if qty > 0 else "sell", notional=round(add, 2),
                    why="scale_in"):
                meta["tranches"] = 2

    # Entries: skip the noisy first 10 minutes, stop opening after 20:30Z.
    if mins < 14 * 60 + 40 or mins > 20 * 60 + 30:
        save_state(state)
        return state
    gross = sum(abs(float(p["qty"])) * prices.get(s, float(p["avg_cost"]))
                for s, p in positions.items())
    # Late-session fill-count guard: if the race fill target is at risk,
    # accept a slightly weaker (still trend-aligned) signal.
    score_bar = ENTRY_SCORE
    if mins >= 19 * 60 + 30 and state["orders_placed"] < TARGET_FILLS:
        score_bar = 0.40
    candidates = [r for r in ranked if abs(r["score"]) >= score_bar
                  and r["symbol"] not in positions]
    # Prefer the strongest names; longs first on ties (cheaper to hold).
    candidates.sort(key=lambda r: (abs(r["score"]), r["score"]), reverse=True)
    for cand in candidates:
        if len(positions) >= MAX_POSITIONS:
            break
        direction = 1 if cand["score"] > 0 else -1
        # Trade with the session, not against it: direction must agree
        # with the index session return and with 15-minute momentum, and
        # we never chase a price stretched far from VWAP.
        if direction * spy_ret < -0.0005:
            continue
        if direction * cand["mom15"] < 0:
            continue
        if direction * (cand["price"] / cand["vwap"] - 1.0) > 0.006:
            continue
        target = equity * MAX_PER_NAME
        if direction < 0:
            target *= SHORT_SIZE_FACTOR
        target *= min(1.0, abs(cand["score"]) / 0.9 + 0.35)
        first = round(target * FIRST_TRANCHE, 2)
        if gross + first > equity * MAX_GROSS or first < 50:
            continue
        if send(cand["symbol"], "buy" if direction > 0 else "sell",
                notional=first, why="entry"):
            gross += first
            positions[cand["symbol"]] = {"qty": "1", "avg_cost": cand["price"]}
            state["meta"][cand["symbol"]] = {
                "entry": cand["price"], "opened_min": mins,
                "peak": cand["price"], "tranches": 1}
    save_state(state)
    log("cycle_done", equity=equity, day_ret=round(day_ret, 5),
        open_positions=sorted(positions), orders=state["orders_placed"])
    return state


# --- backtest on public 5-minute bars ---------------------------------------
def backtest(universe):
    """Replay the most recent complete session in 5d/5m Yahoo data."""
    data = {}
    for sym in universe:
        try:
            data[sym] = fetch_bars(sym, "5m", "5d")
        except Exception as exc:
            log("backtest_data_error", symbol=sym, error=str(exc)[:120])
    if "SPY" not in data:
        print("backtest: no SPY data")
        return 1
    days = sorted({datetime.fromtimestamp(b["ts"], timezone.utc).date()
                   for b in data["SPY"]})
    # Use the last day with a near-full session (>=60 five-minute bars).
    chosen = None
    for day in reversed(days):
        count = sum(1 for b in data["SPY"]
                    if datetime.fromtimestamp(b["ts"], timezone.utc).date() == day)
        if count >= 60:
            chosen = day
            break
    if chosen is None:
        print("backtest: no complete session in range")
        return 1
    series = {}
    for sym, bars in data.items():
        day_bars = [b for b in bars
                    if datetime.fromtimestamp(b["ts"], timezone.utc).date() == chosen]
        if len(day_bars) >= 40:
            series[sym] = day_bars
    equity, peak, max_dd, fills = 100000.0, 100000.0, 0.0, 0
    start_equity = equity
    open_pos = {}
    halted = False
    n_bars = min(len(v) for v in series.values())
    for i in range(10, n_bars):
        spy = series["SPY"]
        spy_ret = spy[i]["close"] / spy[0]["open"] - 1.0
        marks = {s: series[s][i]["close"] for s in series}
        unreal = sum(p["qty"] * (marks[s] - p["entry"])
                     for s, p in open_pos.items())
        equity_now = equity + unreal
        peak = max(peak, equity_now)
        max_dd = max(max_dd, 1.0 - equity_now / peak)
        day_ret = equity_now / start_equity - 1.0
        last = i >= n_bars - 3
        if last or day_ret <= DAILY_STOP or day_ret >= PROFIT_LOCK:
            for sym, pos in list(open_pos.items()):
                equity += pos["qty"] * (marks[sym] - pos["entry"])
                fills += 1
                del open_pos[sym]
            halted = True
            if last:
                break
            continue
        if halted:
            continue
        scored = []
        for sym, bars in series.items():
            info = score_symbol(bars[:i + 1], spy_ret, bar_minutes=5)
            if info:
                info["symbol"] = sym
                scored.append(info)
        scores = {r["symbol"]: r["score"] for r in scored}
        for sym, pos in list(open_pos.items()):
            direction = 1 if pos["qty"] > 0 else -1
            move = direction * (marks[sym] / pos["entry"] - 1.0)
            pos["peak_move"] = max(pos["peak_move"], move)
            if (move <= -STOP_PCT
                    or (pos["peak_move"] >= TRAIL_ARM_PCT
                        and move <= pos["peak_move"] - TRAIL_GAP_PCT)
                    or direction * scores.get(sym, 0.0) < -0.35):
                equity += pos["qty"] * (marks[sym] - pos["entry"])
                fills += 1
                del open_pos[sym]
            elif (pos["tranches"] == 1 and move >= SCALE_IN_PCT
                    and direction * scores.get(sym, 0.0) >= ENTRY_SCORE):
                add_qty = direction * (equity * MAX_PER_NAME
                                       * (1.0 - FIRST_TRANCHE)) / marks[sym]
                pos["entry"] = ((pos["entry"] * pos["qty"]
                                 + marks[sym] * add_qty)
                                / (pos["qty"] + add_qty))
                pos["qty"] += add_qty
                pos["tranches"] = 2
                fills += 1
        gross = sum(abs(p["qty"]) * marks[s] for s, p in open_pos.items())
        cands = sorted((r for r in scored
                        if abs(r["score"]) >= ENTRY_SCORE
                        and r["symbol"] not in open_pos),
                       key=lambda r: abs(r["score"]), reverse=True)
        for cand in cands:
            if len(open_pos) >= MAX_POSITIONS:
                break
            direction = 1 if cand["score"] > 0 else -1
            if direction * spy_ret < -0.0005:
                continue
            if direction * cand["mom15"] < 0:
                continue
            if direction * (cand["price"] / cand["vwap"] - 1.0) > 0.006:
                continue
            target = equity * MAX_PER_NAME * min(
                1.0, abs(cand["score"]) / 0.9 + 0.35)
            if direction < 0:
                target *= SHORT_SIZE_FACTOR
            first = target * FIRST_TRANCHE
            if gross + first > equity * MAX_GROSS:
                continue
            open_pos[cand["symbol"]] = {
                "qty": direction * first / cand["price"],
                "entry": cand["price"], "peak_move": 0.0, "tranches": 1}
            gross += first
            fills += 1
    ret = equity / start_equity - 1.0
    gamma = 10.0
    # Two-split MPPM illustration: this session plus a flat second split.
    g = [((1.0 + ret) ** (1.0 - gamma)) + 1.0]
    mppm = (252.0 / (1.0 - gamma)) * math.log(g[0] / 2.0)
    print(json.dumps({"backtest_day": str(chosen), "symbols": sorted(series),
                      "fills": fills, "return_pct": round(ret * 100, 4),
                      "max_drawdown_pct": round(max_dd * 100, 4),
                      "mppm_gamma10_two_split_illustration": round(mppm, 3)},
                     indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="print signals only, place no orders")
    parser.add_argument("--once", action="store_true",
                        help="run a single cycle and exit")
    parser.add_argument("--backtest", action="store_true",
                        help="simulate the last complete session and exit")
    parser.add_argument("--interval", type=int, default=60,
                        help="seconds between live cycles")
    args = parser.parse_args()
    universe = [s.strip().upper() for s in
                os.environ.get("BOT_UNIVERSE", ",".join(DEFAULT_UNIVERSE))
                .split(",") if s.strip()]
    if args.backtest:
        return backtest(universe)
    venue = Venue()
    if not args.dry_run:
        if not venue.key:
            print("CT_API_KEY or PREDICTED_KEY_FILE is required", file=sys.stderr)
            return 2
        if len(venue.commit8) != 8:
            print("MF_COMMIT8 must be the 8-char submitted commit prefix",
                  file=sys.stderr)
            return 2
        instruments = venue.stock_instruments()
        if instruments:
            kept = [s for s in universe if s in instruments
                    and instruments[s].get("status") == "active"]
            log("universe_filter", kept=kept,
                dropped=[s for s in universe if s not in kept])
            if kept:
                universe = kept
    state = load_state()
    while True:
        try:
            state = run_cycle(venue, state, universe, args.dry_run)
        except Exception as exc:
            log("cycle_error", error=str(exc)[:300])
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
