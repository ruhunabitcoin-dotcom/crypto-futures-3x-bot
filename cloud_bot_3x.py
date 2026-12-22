import json
import os
import time
from datetime import datetime, timezone
import pandas as pd
import requests

BASE_URL = "https://data-api.binance.vision"
STATE_FILE = "futures_portfolio.json"
COINS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT"]
INITIAL_BALANCE = 100.0
LEVERAGE = 3
RISK_PER_TRADE = 0.03
MAX_POSITIONS = 4
FEE_RATE = 0.0006  # 0.06% Futures taker fee

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
EVENT_NAME = os.environ.get("GITHUB_EVENT_NAME", "")

def send_telegram(msg):
    if not BOT_TOKEN or not CHAT_ID:
        print("Telegram credentials not set.")
        return
    try:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": CHAT_ID, "text": msg}, timeout=10)
    except Exception as e:
        print(f"Telegram error: {e}")

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    return {
        "balance": INITIAL_BALANCE,
        "leverage": LEVERAGE,
        "open_positions": {},
        "closed_trades": [],
        "last_checked_candle": {},
        "scanner": {},
        "last_updated": ""
    }

def fetch_klines(symbol, interval="4h", limit=250):
    url = f"{BASE_URL}/api/v3/klines"
    r = requests.get(url, params={"symbol": symbol, "interval": interval, "limit": limit}, timeout=15)
    r.raise_for_status()
    cols = ["open_time", "open", "high", "low", "close", "volume", "close_time", "qav", "trades", "tb", "tq", "ignore"]
    df = pd.DataFrame(r.json(), columns=cols)
    for col in ["open", "high", "low", "close", "volume"]:
        df[col] = df[col].astype(float)
    df["open_time"] = df["open_time"].astype(int)
    df["close_time"] = df["close_time"].astype(int)
    return df

def fetch_price(symbol):
    url = f"{BASE_URL}/api/v3/ticker/price"
    r = requests.get(url, params={"symbol": symbol}, timeout=10)
    r.raise_for_status()
    return float(r.json()["price"])

def add_indicators(df):
    df["ema20"] = df["close"].ewm(span=20, adjust=False).mean()
    df["ema50"] = df["close"].ewm(span=50, adjust=False).mean()
    df["ema200"] = df["close"].ewm(span=200, adjust=False).mean()

    hl = df["high"] - df["low"]
    hc = (df["high"] - df["close"].shift()).abs()
    lc = (df["low"] - df["close"].shift()).abs()
    tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()

    up_move = df["high"].diff()
    down_move = -df["low"].diff()
    plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
    minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
    tr_s = tr.ewm(alpha=1/14, adjust=False).mean().replace(0, 1e-10)
    plus_di = 100 * (plus_dm.ewm(alpha=1/14, adjust=False).mean() / tr_s)
    minus_di = 100 * (minus_dm.ewm(alpha=1/14, adjust=False).mean() / tr_s)
    dx = 100 * ((plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, 1e-10))
    df["adx"] = dx.ewm(alpha=1/14, adjust=False).mean()
    return df

def main():
    state = load_state()
    state_changed = False
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    for symbol in COINS:
        try:
            live_price = fetch_price(symbol)

            # 1. Check Open Positions (LIQ, SL, TP)
            if symbol in state["open_positions"]:
                pos = state["open_positions"][symbol]
                side = pos["side"]
                entry = pos["entry_price"]
                qty = pos["qty"]
                margin = pos["margin"]
                df15 = fetch_klines(symbol, interval="15m", limit=16)

                hit_reason = None
                exit_price = None
                last_check = pos.get("last_check_ts", pos["opened_ts"])

                for _, c in df15.iloc[:-1].iterrows():
                    if int(c["close_time"]) <= last_check:
                        continue
                    if side == "LONG":
                        if c["low"] <= pos["liq"]:
                            hit_reason, exit_price = "LIQ", pos["liq"]
                            break
                        elif c["low"] <= pos["sl"]:
                            hit_reason, exit_price = "SL", pos["sl"]
                            break
                        elif c["high"] >= pos["tp"]:
                            hit_reason, exit_price = "TP", pos["tp"]
                            break
                    else:
                        if c["high"] >= pos["liq"]:
                            hit_reason, exit_price = "LIQ", pos["liq"]
                            break
                        elif c["high"] >= pos["sl"]:
                            hit_reason, exit_price = "SL", pos["sl"]
                            break
                        elif c["low"] <= pos["tp"]:
                            hit_reason, exit_price = "TP", pos["tp"]
                            break

                if hit_reason is None:
                    if side == "LONG":
                        if live_price <= pos["liq"]:
                            hit_reason, exit_price = "LIQ", live_price
                        elif live_price <= pos["sl"]:
                            hit_reason, exit_price = "SL", live_price
                        elif live_price >= pos["tp"]:
                            hit_reason, exit_price = "TP", live_price
                    else:
                        if live_price >= pos["liq"]:
                            hit_reason, exit_price = "LIQ", live_price
                        elif live_price >= pos["sl"]:
                            hit_reason, exit_price = "SL", live_price
                        elif live_price <= pos["tp"]:
                            hit_reason, exit_price = "TP", live_price

                if hit_reason:
                    if hit_reason == "LIQ":
                        net_pnl = -margin
                    else:
                        raw_pnl = (exit_price - entry) * qty if side == "LONG" else (entry - exit_price) * qty
                        fees = (entry + exit_price) * qty * FEE_RATE
                        net_pnl = max(-margin, raw_pnl - fees)

                    state["balance"] = round(max(0.0, state["balance"] + net_pnl), 2)
                    state["closed_trades"].append({
                        "symbol": symbol,
                        "side": side,
                        "margin": margin,
                        "entry_price": entry,
                        "exit_price": round(exit_price, 4),
                        "reason": hit_reason,
                        "net_pnl": round(net_pnl, 2),
                        "closed_at": now_str
                    })
                    del state["open_positions"][symbol]
                    state_changed = True
                    icon = "✅" if net_pnl > 0 else "❌"
                    send_telegram(
                        f"{icon} [3x FUTURES CLOSE - {hit_reason}]\n"
                        f"{symbol} {side}\n"
                        f"Entry: ${entry} -> Exit: ${round(exit_price, 4)}\n"
                        f"Net PnL: ${net_pnl:+.2f}\n"
                        f"New Balance: ${state['balance']:.2f}"
                    )
                else:
                    pos["live_price"] = live_price
                    raw_pnl = (live_price - entry) * qty if side == "LONG" else (entry - live_price) * qty
                    pos["unrealized_pnl"] = round(raw_pnl, 2)
                    pos["last_check_ts"] = int(df15.iloc[-2]["close_time"])
                    state_changed = True

            # 2. Check 4H Signal on closed candle
            df4 = add_indicators(fetch_klines(symbol, interval="4h", limit=250))
            prev = df4.iloc[-2]
            prev2 = df4.iloc[-3]
            closed_ts = int(prev["open_time"])

            state["scanner"][symbol] = {
                "price": round(live_price, 4),
                "trend": "BULLISH" if prev["close"] > prev["ema200"] else "BEARISH",
                "ema_state": "EMA20 > EMA50" if prev["ema20"] > prev["ema50"] else "EMA20 < EMA50",
                "adx": round(float(prev["adx"]), 1)
            }

            if state["last_checked_candle"].get(symbol) != closed_ts:
                state["last_checked_candle"][symbol] = closed_ts
                state_changed = True

                if symbol not in state["open_positions"] and len(state["open_positions"]) < MAX_POSITIONS and state["balance"] > 5.0:
                    new_side = None
                    if prev["adx"] > 20 and prev["atr"] > 0:
                        if prev["close"] > prev["ema200"] and prev2["ema20"] <= prev2["ema50"] and prev["ema20"] > prev["ema50"]:
                            new_side = "LONG"
                        elif prev["close"] < prev["ema200"] and prev2["ema20"] >= prev2["ema50"] and prev["ema20"] < prev["ema50"]:
                            new_side = "SHORT"

                    if new_side:
                        atr_val = float(prev["atr"])
                        sl = live_price - (2.0 * atr_val) if new_side == "LONG" else live_price + (2.0 * atr_val)
                        tp = live_price + (5.0 * atr_val) if new_side == "LONG" else live_price - (5.0 * atr_val)
                        liq_dist = live_price * (0.90 / LEVERAGE)
                        liq = live_price - liq_dist if new_side == "LONG" else live_price + liq_dist

                        allocated = sum(p["margin"] for p in state["open_positions"].values())
                        free_margin = max(0.0, state["balance"] - allocated)
                        max_margin = min(state["balance"] * 0.25, free_margin)
                        sl_dist = abs(live_price - sl)

                        if sl_dist > 0 and max_margin >= 2.0:
                            notional = min(((state["balance"] * RISK_PER_TRADE) / sl_dist) * live_price, max_margin * LEVERAGE)
                            margin = round(notional / LEVERAGE, 2)
                            qty = notional / live_price
                            now_ms = int(time.time() * 1000)

                            state["open_positions"][symbol] = {
                                "side": new_side,
                                "entry_price": round(live_price, 4),
                                "live_price": round(live_price, 4),
                                "sl": round(sl, 4),
                                "tp": round(tp, 4),
                                "liq": round(liq, 4),
                                "margin": margin,
                                "notional": round(notional, 2),
                                "qty": qty,
                                "unrealized_pnl": 0.0,
                                "opened_ts": now_ms,
                                "last_check_ts": now_ms,
                                "opened_at": now_str
                            }
                            side_icon = "🟢" if new_side == "LONG" else "🔴"
                            send_telegram(
                                f"{side_icon} [3x FUTURES OPEN]\n"
                                f"{new_side} {symbol} @ ${round(live_price, 4)}\n"
                                f"Margin: ${margin} (x3 = ${round(notional, 2)})\n"
                                f"SL: ${round(sl, 4)} | TP: ${round(tp, 4)}\n"
                                f"Liq: ${round(liq, 4)} | Risk: 3%"
                            )

            time.sleep(0.2)
        except Exception as e:
            print(f"Error on {symbol}: {e}")

    if state_changed or not os.path.exists(STATE_FILE):
        state["last_updated"] = now_str
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)

    if EVENT_NAME == "workflow_dispatch":
        send_telegram(
            f"⚡ 3x Futures Cloud Bot Ready!\n"
            f"Balance: ${state['balance']:.2f} (Leverage: {LEVERAGE}x)\n"
            f"Open Trades: {len(state['open_positions'])} / {MAX_POSITIONS}\n"
            f"Closed Trades: {len(state['closed_trades'])}\n"
            f"Monitoring 8 Top Coins 24/7!"
        )
    print(f"Run finished at {now_str}. Balance: ${state['balance']:.2f}")

if __name__ == "__main__":
    main()
