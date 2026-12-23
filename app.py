import os, time, json, base64, sqlite3, secrets, httpx
import pandas as pd
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

app = FastAPI()

@app.middleware("http")
async def lock(req, call_next):
    pw = os.getenv("APP_PASSWORD")
    if not pw:
        if os.getenv("RENDER"): return Response("Set APP_PASSWORD", 503)
        return await call_next(req)
    try: given = base64.b64decode(req.headers.get("authorization", "")[6:]).decode().split(":", 1)[1]
    except Exception: given = ""
    if not secrets.compare_digest(given.encode(), pw.encode()):
        return Response("401", 401, {"WWW-Authenticate": 'Basic realm="TRADER AI"'})
    return await call_next(req)

@app.get("/manifest.json")
def manifest(): return FileResponse("manifest.json")
@app.get("/icon.png")
def icon(): return FileResponse("icon.png")
SEC = {"1m":60,"5m":300,"15m":900,"1h":3600,"4h":14400,"1d":86400}
TD = {"1m":"1min","5m":"5min","15m":"15min","1h":"1h","4h":"4h","1d":"1day"}
FEE = 0.001

def db(q, p=()):
    c = sqlite3.connect("trader.db")
    with c:
        r = c.execute(q, p).fetchall()
    c.close(); return r
db("create table if not exists trades(id integer primary key,symbol,side,qty,entry,sl,tp,exit,pnl,source,opened,closed)")
db("create table if not exists account(id integer primary key,start)")
db("insert or ignore into account values(1,10000)")
db("create table if not exists analyses(ts,symbol,tf,signal,price,confidence)")

def candles(symbol, tf):
    if tf not in SEC: raise HTTPException(400, "Bad timeframe")
    symbol = symbol.upper().strip(); key = os.getenv("TWELVEDATA_KEY")
    try:
        if "/" not in symbol and symbol.endswith("USDT"):
            r = httpx.get("https://data-api.binance.vision/api/v3/klines", params=dict(symbol=symbol, interval=tf, limit=1000), timeout=15)
            r.raise_for_status()
            rows = [[x[0]//1000, *map(float, x[1:6])] for x in r.json()]; src = "Binance"
        else:
            if not key: raise HTTPException(400, "للأسهم والعملات أضف TWELVEDATA_KEY")
            j = httpx.get("https://api.twelvedata.com/time_series", params=dict(symbol=symbol, interval=TD[tf], outputsize=1000, timezone="UTC", apikey=key), timeout=15).json()
            if "values" not in j: raise HTTPException(502, j.get("message", "No data"))
            rows = [[int(pd.Timestamp(v["datetime"], tz="UTC").timestamp()), *[float(v.get(k, 0)) for k in ("open","high","low","close","volume")]] for v in j["values"][::-1]]
            src = "Twelve Data"
    except httpx.HTTPError as e:
        raise HTTPException(502, f"تعذر جلب البيانات: {type(e).__name__}")
    d = pd.DataFrame(rows, columns=["time","open","high","low","close","volume"])
    return d, src

def indicators(d):
    d = d.copy(); c = d.close
    d["ema20"] = c.ewm(span=20, adjust=False).mean(); d["ema50"] = c.ewm(span=50, adjust=False).mean()
    d["sma200"] = c.rolling(200).mean()
    ch = c.diff(); up = ch.clip(lower=0).ewm(alpha=1/14, adjust=False).mean(); dn = (-ch.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    d["rsi"] = 100 * up / (up + dn)
    m = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    d["macdh"] = m - m.ewm(span=9, adjust=False).mean()
    tr = pd.concat([d.high-d.low, (d.high-c.shift()).abs(), (d.low-c.shift()).abs()], axis=1).max(axis=1)
    d["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    d["res"] = d.high.rolling(50).max().shift(); d["sup"] = d.low.rolling(50).min().shift()
    d["vavg"] = d.volume.rolling(20).mean()
    return d

def score(r, p):
    s = []
    def add(v, t): s.append((v, t))
    if r.close > r.ema20 > r.ema50: add(2, "اتجاه صاعد / Uptrend (EMA20>EMA50)")
    elif r.close < r.ema20 < r.ema50: add(-2, "اتجاه هابط / Downtrend")
    else: add(0, "عرضي / Sideways")
    if r.sma200 == r.sma200: add(1 if r.close > r.sma200 else -1, "السعر مقابل MA200")
    add(1 if r.macdh > p.macdh else -1, "زخم MACD")
    if r.rsi < 30: add(1, "RSI تشبع بيعي")
    elif r.rsi > 70: add(-1, "RSI تشبع شرائي")
    vol = r.volume > 1.5*r.vavg
    if r.close > r.res: add(2 if vol else 1, "اختراق مقاومة / Breakout")
    if r.close < r.sup: add(-2 if vol else -1, "كسر دعم / Breakdown")
    body = abs(r.close-r.open); low = min(r.open, r.close)-r.low; high = r.high-max(r.open, r.close)
    if r.close > r.open and p.close < p.open and r.close >= p.open and r.open <= p.close: add(1, "ابتلاع صاعد")
    if r.close < r.open and p.close > p.open and r.close <= p.open and r.open >= p.close: add(-1, "ابتلاع هابط")
    if low > 2*body and high < body: add(1, "مطرقة / Hammer")
    if high > 2*body and low < body: add(-1, "شهاب / Shooting star")
    return sum(v for v, _ in s), [t + f" ({v:+d})" for v, t in s]

def signals(d, name, th=4):
    rows = list(d.itertuples()); out = [0]*len(rows)
    for i in range(200, len(rows)):
        r, p = rows[i], rows[i-1]
        if name == "combined":
            x = score(r, p)[0]; out[i] = 1 if x >= th else -1 if x <= -th else 0
        elif name == "ema":
            out[i] = 1 if r.ema20 > r.ema50 and p.ema20 <= p.ema50 else -1 if r.ema20 < r.ema50 and p.ema20 >= p.ema50 else 0
        else:
            out[i] = 1 if p.rsi < 30 <= r.rsi else -1 if p.rsi > 70 >= r.rsi else 0
    return out

def simulate(d, sig, a, b):
    rows = list(d.itertuples()); eq = peak = 1.0; dd = 0; res = []; pos = None
    for i in range(a, b):
        r = rows[i]
        if pos is None and sig[i-1]:
            side, e, atr = sig[i-1], r.open, rows[i-1].atr
            pos = (side, e, e-side*1.5*atr, e+side*3*atr)
        if pos:
            side, e, sl, tp = pos
            hit_sl = r.low <= sl if side == 1 else r.high >= sl
            hit_tp = r.high >= tp if side == 1 else r.low <= tp
            x = (min(sl, r.open) if side == 1 else max(sl, r.open)) if hit_sl else tp if hit_tp else r.close if i == b-1 else None
            if x is not None:
                ret = side*(x-e)/e - 2*FEE; res.append(ret); eq *= 1+ret; pos = None
                peak = max(peak, eq); dd = max(dd, 1-eq/peak)
    win = sum(x for x in res if x > 0); loss = -sum(x for x in res if x <= 0)
    n = len(res); w = sum(x > 0 for x in res)
    return dict(trades=n, wins=w, losses=n-w, win_rate=round(100*w/n, 1) if n else None, net=round(100*(eq-1), 2), max_dd=round(100*dd, 2), profit_factor=round(win/loss, 2) if loss else None)

def fresh(symbol, tf):
    d, src = candles(symbol, tf); now = time.time()
    d = d[d.time + SEC[tf] <= now]
    if len(d) < 250: raise HTTPException(422, "بيانات ناقصة — لا توصية")
    if now - (d.time.iloc[-1] + SEC[tf]) > 2*SEC[tf]: raise HTTPException(422, "البيانات قديمة أو السوق مغلق — لا توصية")
    return indicators(d.reset_index(drop=True)), src

@app.get("/api/analyze")
def analyze(symbol: str, tf: str = "1h"):
    d, src = fresh(symbol, tf); r, p = d.iloc[-1], d.iloc[-2]
    x, why = score(r, p); side = 1 if x >= 4 else -1 if x <= -4 else 0
    sig = {1:"BUY", -1:"SELL", 0:"WAIT"}[side]; conf = min(100, round(abs(x)/8*100))
    bt = simulate(d, signals(d, "combined"), int(len(d)*.7), len(d))
    db("insert into analyses values(?,?,?,?,?,?)", (time.time(), symbol.upper(), tf, sig, r.close, conf))
    return dict(signal=sig, confidence=conf, reasons=why, price=r.close, rsi=round(r.rsi, 1), support=r.sup, resistance=r.res,
        sl=r.close-side*1.5*r.atr if side else None, tp=r.close+side*3*r.atr if side else None,
        source=src, updated=int(r.time)+SEC[tf], history=bt,
        candles=d[["time","open","high","low","close"]].tail(200).to_dict("records"))

@app.get("/api/backtest")
def backtest(symbol: str, tf: str = "1h"):
    d, src = candles(symbol, tf); d = indicators(d[d.time + SEC[tf] <= time.time()].reset_index(drop=True))
    if len(d) < 500: raise HTTPException(422, "بيانات ناقصة")
    cut = int(len(d)*.7)
    th = max((3, 4, 5), key=lambda t: simulate(d, signals(d, "combined", t), 201, cut)["net"])
    return dict(threshold_from_train=th, test={n: simulate(d, signals(d, n, th), cut, len(d)) for n in ("combined", "ema", "rsi")})

def price(symbol): return float(fresh(symbol, "1m")[0].close.iloc[-1])

class Order(BaseModel):
    symbol: str; side: int; amount: float; sl: float | None = None; tp: float | None = None; source: str = "manual"

def close_trade(i, side, qty, entry, x):
    pnl = side*(x-entry)*qty - FEE*qty*(entry+x)
    db("update trades set exit=?,pnl=?,closed=? where id=? and closed is null", (x, pnl, time.time(), i))

@app.get("/api/account")
def account():
    opened = []
    for i, s, side, q, e, sl, tp in db("select id,symbol,side,qty,entry,sl,tp from trades where closed is null"):
        try: now = price(s)
        except HTTPException: now = None
        if now and ((sl and side*(now-sl) <= 0) or (tp and side*(now-tp) >= 0)): close_trade(i, side, q, e, now); continue
        opened.append(dict(id=i, symbol=s, side=side, entry=e, pnl=side*(now-e)*q if now else None))
    start = db("select start from account")[0][0]
    closed = db("select symbol,side,entry,exit,pnl,source from trades where closed is not null order by closed")
    bal = start; curve = [bal]
    for t in closed: bal += t[4]; curve.append(bal)
    rate = lambda l: round(100*sum(t[4] > 0 for t in l)/len(l), 1) if l else None
    return dict(balance=bal, total_pnl=bal-start, win_rate=rate(closed), ai_win_rate=rate([t for t in closed if t[5] == "ai"]),
        open=opened, closed=closed[::-1], curve=curve, log=db("select ts,symbol,tf,signal,price,confidence from analyses order by ts desc limit 20"))

@app.post("/api/order")
def order(o: Order):
    a = account(); used = sum(q*e for q, e in db("select qty,entry from trades where closed is null"))
    if o.side not in (1, -1) or not 0 < o.amount <= a["balance"]-used: raise HTTPException(400, "مبلغ غير صالح أو الرصيد لا يكفي")
    p = price(o.symbol)
    db("insert into trades(symbol,side,qty,entry,sl,tp,source,opened) values(?,?,?,?,?,?,?,?)", (o.symbol.upper(), o.side, o.amount/p, p, o.sl, o.tp, o.source, time.time()))
    return {"ok": True}

@app.post("/api/close/{i}")
def close(i: int):
    t = db("select symbol,side,qty,entry from trades where id=? and closed is null", (i,))
    if not t: raise HTTPException(404, "غير موجودة")
    close_trade(i, *t[0][1:], price(t[0][0])); return {"ok": True}

@app.post("/api/reset")
def reset(start: float = 10000):
    if start <= 0: raise HTTPException(400, "رصيد غير صالح")
    db("delete from trades"); db("update account set start=?", (start,)); return {"ok": True}

@app.post("/api/vision")
async def vision(file: UploadFile, lang: str = "ar"):
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key: raise HTTPException(400, "أضف ANTHROPIC_API_KEY")
    raw = await file.read()
    if file.content_type not in ("image/jpeg","image/png","image/webp") or len(raw) > 5_000_000:
        raise HTTPException(400, "صورة JPG/PNG/WEBP أقل من 5MB")
    prompt = f"Reply in {'Arabic' if lang=='ar' else 'English'}. First say whether this chart image is clear enough; if not a readable chart, stop. Then report visible trend, candle patterns, support/resistance, indicators. Never invent numbers you cannot read. End with BUY, SELL or WAIT, stating it is an image-only reading."
    try:
     async with httpx.AsyncClient(timeout=120) as c:
        r = await c.post("https://api.anthropic.com/v1/messages", headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
            json={"model": "claude-sonnet-5-6", "max_tokens": 3000, "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": file.content_type, "data": base64.b64encode(raw).decode()}},
                {"type": "text", "text": prompt}]}]})
    except httpx.HTTPError as e:
        raise HTTPException(502, f"تعذر الاتصال بخدمة التحليل: {type(e).__name__}")
    if r.status_code != 200: raise HTTPException(502, f"فشل تحليل الصورة ({r.status_code}): {r.text[:300]}")
    return {"report": "".join(b.get("text", "") for b in r.json()["content"])}

@app.get("/")
def home(): return FileResponse("index.html")
