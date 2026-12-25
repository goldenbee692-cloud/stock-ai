"""Stock AI: stock research and paper trading. No real money, no broker."""
import os, sqlite3, threading, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET
from flask import Flask, Response, redirect, render_template, request
import yfinance as yf

app = Flask(__name__)
DB = os.getenv("DB_PATH", "stockai.db")
SYMBOLS = [s.strip().upper() for s in os.getenv("SYMBOLS", "AMZN,TSLA,NVDA,SPCX").split(",") if s.strip()]
TOPICS = ["Amazon", "Tesla", "SpaceX", "Anthropic", "NVIDIA"]
START_CASH = 10000.0
# Each preset: share of cash per buy, stop-loss
PRESETS = {"Conservative": (0.05, 0.03), "Balanced": (0.10, 0.05), "Aggressive": (0.20, 0.08)}
cache = {}

def cached(key, seconds, fn):
    hit = cache.get(key)
    if hit and time.time() - hit[0] < seconds:
        return hit[1]
    try:
        value = fn()
    except Exception:
        value = None
    cache[key] = (time.time(), value)
    return value

def analyse(symbol):
    def load():
        c = yf.Ticker(symbol).history(period="6mo")["Close"].dropna()
        if len(c) < 15:
            return None
        fast, slow = c.tail(10).mean(), c.tail(50).mean()
        d = c.diff().tail(14)
        up, down = d.clip(lower=0).sum(), -d.clip(upper=0).sum()
        rsi = 100 * up / (up + down) if up + down else 50
        signal = "Buy" if fast > slow and rsi < 70 else "Sell" if fast < slow or rsi > 80 else "Hold"
        return {"day": c.index[-1].date().isoformat(), "price": float(c.iloc[-1]), "change": float((c.iloc[-1] / c.iloc[-2] - 1) * 100),
                "rsi": float(rsi), "signal": signal}
    return cached("p" + symbol, 300, load)

def news(topic):
    def load():
        url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(topic + " stock when:1d")
        with urllib.request.urlopen(url, timeout=8) as r:
            items = ET.fromstring(r.read()).findall("./channel/item")[:5]
        return [(i.findtext("title"), i.findtext("link")) for i in items]
    return cached("n" + topic, 300, load) or []

def db():
    con = sqlite3.connect(DB)
    con.execute("CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY, at TEXT DEFAULT CURRENT_TIMESTAMP,"
                " symbol TEXT, side TEXT, qty REAL, price REAL)")
    return con

def portfolio(con):
    cash, held = START_CASH, {}
    for sym, side, qty, price in con.execute("SELECT symbol,side,qty,price FROM trades ORDER BY id"):
        q, cost = held.get(sym, (0, 0))
        if side == "buy":
            cash -= qty * price
            held[sym] = (q + qty, cost + qty * price)
        else:
            cash += qty * price
            held.pop(sym, None)
    return cash, held

BOT_PRESET = "Balanced"
status = {"text": "starting"}

def market_open():
    now = datetime.now(ZoneInfo("America/New_York"))
    return now.weekday() < 5 and (9, 30) <= (now.hour, now.minute) < (16, 0)

def bot_check():
    if not market_open():
        return "waiting, the US market is closed"
    size, stop = PRESETS[BOT_PRESET]
    today = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    utc_day = datetime.now(timezone.utc).date().isoformat()
    fresh = 0
    for sym in SYMBOLS:
        d = analyse(sym)
        if not d or d["day"] != today:
            continue  # no price for today (holiday or data problem)
        fresh += 1
        con = db()
        con.execute("BEGIN IMMEDIATE")
        cash, held = portfolio(con)
        sold_today = con.execute("SELECT 1 FROM trades WHERE symbol=? AND side='sell' AND date(at)=?",
                                 (sym, utc_day)).fetchone()
        side, qty = None, 0
        if sym in held:
            q, cost = held[sym]
            if d["signal"] == "Sell" or d["price"] * q / cost - 1 <= -stop:
                side, qty = "sell", q
        elif d["signal"] == "Buy" and not sold_today:
            side, qty = "buy", cash * size / d["price"]
        if side and qty > 0:
            con.execute("INSERT INTO trades(symbol,side,qty,price) VALUES(?,?,?,?)", (sym, side, qty, d["price"]))
        con.commit()
        con.close()
    return "checked the market" if fresh else "waiting, no prices for today"

def bot_loop():
    while True:
        try:
            result = bot_check()
        except Exception as e:
            print("bot error:", e, flush=True)
            result = "had an error, trying again soon"
        status["text"] = result + " at " + datetime.now(timezone.utc).strftime("%H:%M UTC")
        time.sleep(300)

@app.before_request
def guard():
    pw = os.getenv("APP_PASSWORD")
    if pw and request.path != "/health" and (not request.authorization or request.authorization.password != pw):
        return Response("Password needed", 401, {"WWW-Authenticate": 'Basic realm="Stock AI"'})

@app.get("/health")
def health():
    return "ok"

@app.get("/")
def home():
    preset = request.args.get("preset", "Balanced")
    preset = preset if preset in PRESETS else "Balanced"
    rows = {s: analyse(s) for s in SYMBOLS}
    con = db()
    cash, held = portfolio(con)
    positions, total = [], cash
    for s, (q, cost) in held.items():
        price = rows[s]["price"] if rows.get(s) else cost / q
        pnl = price * q / cost - 1
        total += price * q
        positions.append((s, q, price, pnl * 100, pnl <= -PRESETS[preset][1]))
    log = con.execute("SELECT at,side,symbol,qty,price FROM trades ORDER BY id DESC LIMIT 10").fetchall()
    con.close()
    page = render_template("index.html", rows=rows, cash=cash, total=total, positions=positions, log=log,
                           preset=preset, presets=PRESETS, news={t: news(t) for t in TOPICS})
    note = "<p><b>Auto bot is on</b> (Balanced): " + status["text"] + ".</p>"
    return page.replace("<h1>Stock AI</h1>", "<h1>Stock AI</h1>" + note)

@app.post("/trade")
def trade():
    sym, side = request.form.get("symbol"), request.form.get("side")
    preset = request.form.get("preset", "Balanced")
    preset = preset if preset in PRESETS else "Balanced"
    data = analyse(sym) if sym in SYMBOLS else None
    if data:
        con = db()
        con.execute("BEGIN IMMEDIATE")
        cash, held = portfolio(con)
        qty = cash * PRESETS[preset][0] / data["price"] if side == "buy" else held.get(sym, (0, 0))[0]
        if side in ("buy", "sell") and qty > 0:
            con.execute("INSERT INTO trades(symbol,side,qty,price) VALUES(?,?,?,?)", (sym, side, qty, data["price"]))
        con.commit()
        con.close()
    return redirect("/?preset=" + preset)

threading.Thread(target=bot_loop, daemon=True).start()
