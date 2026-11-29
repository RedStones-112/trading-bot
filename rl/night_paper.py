"""밤사이 매매(종가 매수 -> 다음 날 시가 매도) 전진 모의검증(2026-11-29). **조회만 하고 주문은 내지 않는다.**
python -m rl.night_paper            -- 장 일정에 맞춰 하루 실행(작업 스케줄러용)
python -m rl.night_paper picks      -- 오늘 후보만 계산해 출력(저장 안 함)
python -m rl.night_paper report     -- 누적 결과
python -m rl.night_paper selftest   -- 체결 판정 점검

종목: **전일까지의 데이터만**으로 계산(swing.py '전일 특성만'과 같은 입력/라벨). 시총 상위 300 중 상위 20.
매수: 15:17에 호가/현재가를 보고 지정가. 매도: 다음 거래일 08:59 예상체결가 기준 지정가, 09:10까지 미체결이면
09:10 종가 - 1호가로 청산. 세 가지 가격을 동시에 판정:
  공격: 매수=최우선 매도호가,  매도=예상가-1호가
  대표: 매수=현재가,          매도=예상가
  수동: 매수=최우선 매수호가,  매도=예상가+1호가
체결 판정(보수적): 지정가를 '뚫고' 지나가야 체결. 매수 지정가 >= 매도호가면 매도호가에 즉시 체결. 미체결 칸은 수익 0.
가정의 한계: 내 주문이 가격에 주는 영향/대기열 순서는 반영 안 함.

결과를 보기 전에 정한 통과 기준: 40거래일 이상, '대표'의 비용 후 일평균 > 0 그리고 누적이 같은 날들의 코스피 초과."""
import glob, io, json, os, sys, time, datetime as dt
import numpy as np
import pandas as pd
import requests
import FinanceDataReader as fdr
from concurrent.futures import ThreadPoolExecutor
from sklearn.ensemble import HistGradientBoostingRegressor
from rl import swing as S
from rl.collect_kr_cap import MARCAP_URL
from rl.collect_minute import KIS

OUT = "rl/data/night"
QUOTE = "/uapi/domestic-stock/v1/quotations/"
FEE, TAX = 0.00015, 0.0020
RULES = {"공격": ("ask", -1), "대표": ("cur", 0), "수동": ("bid", 1)}
SPARE = 10  # 15:17에 못 사는 종목(상한가/정지)을 대신할 후보


def tick(p):
    for lim, t in ((2000, 1), (5000, 5), (20000, 10), (50000, 50), (200000, 100), (500000, 500)):
        if p < lim:
            return t
    return 1000


# ---------- 후보 계산 ----------
def prev_trading_day(day):
    k = fdr.DataReader("KS11", (day - dt.timedelta(days=30)).isoformat())
    return k.index[k.index < pd.Timestamp(day)][-1]


def panel(day):
    """day 전날까지의 일봉. marcap이 늦으면 빠진 날을 FDR로 채움."""
    r = requests.get(MARCAP_URL.format(y=day.year), timeout=300)
    if r.status_code == 200:
        pd.read_parquet(io.BytesIO(r.content), columns=["Date"])  # 깨진 파일로 덮어쓰지 않게
        open(f"rl/data/marcap/marcap-{day.year}.parquet", "wb").write(r.content)
    d = S.load()
    d = {k: v[v.index < pd.Timestamp(day)] for k, v in d.items()}
    last, prev = d["cap"].index[-1], prev_trading_day(day)
    if last < prev:
        codes = d["cap"].iloc[-1].nlargest(450).index

        def get(c):
            for _ in range(3):
                try:
                    x = fdr.DataReader(c, (last - pd.Timedelta(days=7)).date().isoformat())
                    return c, x[(x.index > last) & (x.index <= prev)]
                except Exception:
                    time.sleep(1)
            return c, None

        with ThreadPoolExecutor(8) as ex:
            got = {c: x for c, x in ex.map(get, codes) if x is not None and len(x)}
        if len(got) < 400:
            raise RuntimeError(f"일봉 보충 실패: {len(got)}/450")
        col = lambda c: pd.DataFrame({k: x[c] for k, x in got.items()}).reindex(columns=d["cap"].columns)
        new = {k: col(k) for k in ("Open", "High", "Low", "Close", "Volume")}
        new["ChangesRatio"] = col("Change") * 100
        new["Amount"] = new["Close"] * new["Volume"]
        new["cap"] = (1 + col("Change")).cumprod() * d["cap"].iloc[-1]
        for k in new:
            d[k] = pd.concat([d[k], new[k].astype("float32")])
        avg = d["cap"].rolling(20, min_periods=20).mean()
        d["elig"] = avg.rank(axis=1, ascending=False) <= S.TOP_N
    if d["cap"].index[-1] != prev:
        raise RuntimeError(f"전일({prev.date()}) 데이터 없음: 마지막 {d['cap'].index[-1].date()}")
    return d


def picks(day):
    d = panel(day)
    X, _, _, night = S.features(d)
    label = night.shift(-1)  # t 종가 -> t+1 시가, 입력은 t-1까지
    lag = np.concatenate([X[:1], X[:-1]])
    el = d["elig"].values
    y = label.where(d["elig"]).rank(axis=1, pct=True).values - 0.5
    tr = np.arange(250, len(label) - 1, 2)
    ok = el[tr] & ~np.isnan(y[tr])
    mdl = HistGradientBoostingRegressor(max_iter=150, learning_rate=0.05, max_depth=4, min_samples_leaf=500,
                                        random_state=0, early_stopping=False).fit(lag[tr][ok], y[tr][ok])
    m = el[-1] & d["Close"].iloc[-1].notna().values & (d["Volume"].iloc[-1].values > 0)
    codes = d["cap"].columns[m]
    order = np.argsort(-mdl.predict(X[-1][m]))[:S.K + SPARE]
    return str(d["cap"].index[-1].date()), [str(codes[i]) for i in order]


# ---------- 시세 ----------
def quote(k, code):
    p = {"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code}
    j = k.get(QUOTE + "inquire-asking-price-exp-ccn", "FHKST01010200", p)
    b, e = j["output1"], j["output2"]
    o = k.get(QUOTE + "inquire-price", "FHKST01010100", p)["output"]
    return {"date": str(dt.date.today()), "time": dt.datetime.now().strftime("%H:%M:%S"), "cur": float(o["stck_prpr"]), "bid": float(b["bidp1"]),
            "ask": float(b["askp1"]), "high": float(o["stck_hgpr"]), "low": float(o["stck_lwpr"]),
            "expected": float(e.get("antc_cnpr") or 0), "chg": float(o["prdy_ctrt"]), "halt": o["temp_stop_yn"] == "Y",
            "volume": float(o["acml_vol"]),
            "book": {x: float(b[x]) for i in range(1, 11) for x in (f"askp{i}", f"bidp{i}", f"askp_rsqn{i}", f"bidp_rsqn{i}")}}


def safe(fn, *a):
    for _ in range(3):
        try:
            return fn(*a)
        except Exception as e:
            print(a[1:], "ERR", str(e)[:150], flush=True)
            time.sleep(5)
    return None


def connect():
    k = KIS()
    k.gap = max(k.gap, 0.6)
    return k


# ---------- 체결 판정 ----------
def buy_fill(q, rule, bars):
    """bars: 당일 분봉(DataFrame time/open/high/low/close). -> 체결가 또는 None"""
    limit = q[RULES[rule][0]]
    if limit <= 0:
        return None
    if q["ask"] > 0 and limit >= q["ask"]:
        return q["ask"]
    after = bars[bars.time.dt.strftime("%H:%M") > q["time"][:5]]
    hm = after.time.dt.strftime("%H%M")
    cont, auction = after[hm < "1530"], after[hm >= "1530"]
    if len(cont) and cont.low.min() < limit:
        return limit
    if len(auction) and auction.close.iloc[-1] < limit:
        return float(auction.close.iloc[-1])  # 마감 단일가
    return None


def sell_fill(q, rule, bars):
    ref = q["expected"] or q["cur"]
    limit = ref + RULES[rule][1] * tick(ref)
    w = bars[bars.time.dt.strftime("%H%M") < "0910"]
    if not len(w):
        return None
    if w.open.iloc[0] > limit:
        return float(w.open.iloc[0])  # 시초 단일가
    if w.high.max() > limit:
        return limit
    return float(w.close.iloc[-1] - tick(w.close.iloc[-1]))  # 미체결 -> 09:10 청산


# ---------- 기록 ----------
def path(day):
    return f"{OUT}/{day:%Y%m%d}.json"


def save(day, rec):
    os.makedirs(OUT, exist_ok=True)
    json.dump(rec, open(path(day), "w", encoding="utf-8"), ensure_ascii=False)


def records():
    return {dt.datetime.strptime(os.path.basename(p)[:8], "%Y%m%d").date(): json.load(open(p, encoding="utf-8"))
            for p in sorted(glob.glob(f"{OUT}/2*.json"))}


def wait(hm):
    h, m = map(int, hm.split(":"))
    t = dt.datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
    while (left := (t - dt.datetime.now()).total_seconds()) > 0:
        time.sleep(min(left, 30))


def settle(day):
    """장 마감 후: day의 매수 판정 + 직전 거래일 매수분의 매도 판정."""
    k = connect()
    ds = f"{day:%Y%m%d}"
    probe = safe(k.minute_day, "005930", ds)
    if probe is None:
        raise RuntimeError("분봉 조회 실패 -- 다음 실행에서 재시도")
    recs = records()
    if not len(probe):  # 휴장일: 오늘 기록 폐기
        if day in recs and not recs[day].get("settled"):
            os.remove(path(day))
        print("휴장일")
        return
    cache = {}

    def bars(code):
        if code not in cache:
            cache[code] = safe(k.minute_day, code, ds)
        return cache[code]

    for bd, rec in recs.items():
        if bd >= day or not rec.get("settled") or rec.get("done"):
            continue
        if prev_trading_day(day).date() != bd:
            rec["done"] = "missed"  # 다음 거래일에 실행 못 함 -> 집계 제외
        else:
            for it in rec["items"]:
                q = it.get("sell_q")
                b = bars(it["code"]) if q and q["date"] == str(day) else None  # 휴장일에 받은 옛 호가 제외
                if b is None or not len(b):
                    continue
                it["sell"] = {r: sell_fill(it["sell_q"], r, b) for r in RULES}
                it["ref_open"] = float(b.open.iloc[0])
            rec["done"] = "ok" if all("sell" in i for i in rec["items"]) else "partial"
        save(bd, rec)
    rec = recs.get(day)
    if rec and not rec.get("settled") and rec.get("items"):
        for it in rec["items"]:
            b = bars(it["code"])
            if b is None or not len(b):
                raise RuntimeError(f"{it['code']} 분봉 없음 -- 다음 실행에서 재시도")
            it["buy"] = {r: buy_fill(it["buy_q"], r, b) for r in RULES}
            it["ref_close"] = float(b.close.iloc[-1])
        rec["settled"] = True
        save(day, rec)


def run():
    now = dt.datetime.now()
    day = now.date()
    if day.weekday() >= 5:
        print("주말")
        return
    for bd, rec in records().items():  # 지난 실행에서 마감 판정을 못 한 매수분
        if bd < day and not rec.get("settled") and rec.get("items"):
            safe_settle(bd)
    rec = records().get(day, {})
    pending = [(bd, r) for bd, r in records().items() if bd < day and r.get("settled") and not r.get("done")]
    if not rec and now.strftime("%H%M") < "1515":
        asof, codes = picks(day)
        rec = {"asof": asof, "candidates": codes, "items": []}
        save(day, rec)
        print(f"{day} 후보(기준 {asof}):", " ".join(codes[:S.K]), flush=True)
    if pending and dt.datetime.now().strftime("%H%M") < "0900":
        wait("08:59")
        k = connect()
        for bd, r in pending:
            for it in r["items"]:
                it["sell_q"] = safe(quote, k, it["code"]) if dt.datetime.now().strftime("%H%M") < "0900" else None
            save(bd, r)
    if rec and not rec["items"] and dt.datetime.now().strftime("%H%M") < "1519":
        wait("15:17")
        k = connect()
        for code in rec["candidates"]:
            if len(rec["items"]) >= S.K or dt.datetime.now().strftime("%H%M") >= "1520":
                break
            q = safe(quote, k, code)
            if q and not q["halt"] and q["volume"] > 0 and q["chg"] < 29 and q["ask"] > 0 and q["time"] < "15:20":
                rec["items"].append({"code": code, "buy_q": q})
        save(day, rec)
        print(f"매수 지정가 기록 {len(rec['items'])}종목", flush=True)
    wait("15:35")
    settle(day)
    report()


def safe_settle(day):
    try:
        settle(day)
    except Exception as e:
        print(day, "판정 실패", str(e)[:200])


# ---------- 결과 ----------
def day_returns(rec):
    """-> {규칙: (수익, 매수 체결률)}, 체결 가정(종가->시가) 수익"""
    out = {}
    items = [i for i in rec["items"] if "sell" in i]
    slots = S.K * len(items) / len(rec["items"])  # 매도 기록이 빠진 종목은 칸째 제외
    for r in RULES:
        rets, n = [], 0
        for i in items:
            b, s = i["buy"][r], i["sell"][r]
            n += b is not None
            rets.append((s * (1 - FEE - TAX)) / (b * (1 + FEE)) - 1 if b and s else 0.0)
        out[r] = (sum(rets) / slots, n / len(items))
    ref = sum(i["ref_open"] * (1 - FEE - TAX) / (i["ref_close"] * (1 + FEE)) - 1 for i in items) / slots
    return out, ref


def report():
    done = {d: r for d, r in records().items() if r.get("done") in ("ok", "partial") and any("sell" in i for i in r["items"])}
    if not done:
        print("완료된 매수->매도 기록 없음")
        return
    rows = [day_returns(r) for r in done.values()]
    k = fdr.DataReader("KS11", min(done).isoformat()).Close
    kr = []
    for d in done:  # 같은 날 밤(매수일 종가 -> 다음 거래일 종가)의 코스피
        a = k[k.index >= pd.Timestamp(d)]
        if len(a) > 1:
            kr.append(a.iloc[1] / a.iloc[0] - 1)
    total = lambda x: np.prod(1 + np.array(x)) - 1
    print(f"완료 {len(done)}거래일 ({min(done)}~{max(done)}) / 통과 판단은 40거래일부터")
    for r in RULES:
        x = [o[r][0] for o, _ in rows]
        print(f"  {r}: 누적 {total(x):+.2%}  일평균 {np.mean(x):+.3%}  매수 체결률 {np.mean([o[r][1] for o, _ in rows]):.0%}")
    ref = [f for _, f in rows]
    print(f"  (참고) 종가->시가 전량체결 가정: 누적 {total(ref):+.2%}  일평균 {np.mean(ref):+.3%}")
    print(f"  (참고) 코스피 같은 날: 누적 {total(kr):+.2%}")
    main_x = [o["대표"][0] for o, _ in rows]
    if len(done) >= 40:
        ok = np.mean(main_x) > 0 and total(main_x) > total(kr)
        print("판정:", "통과" if ok else "불통과")


def selftest():
    t = lambda *hm: pd.to_datetime([f"2026-01-02 {x}" for x in hm])
    bars = pd.DataFrame({"time": t("15:17", "15:18", "15:19", "15:30"), "open": [100] * 4, "high": [101] * 4,
                         "low": [90, 100, 100, 99], "close": [100, 100, 100, 99]})
    q = {"time": "15:17:30", "cur": 100, "bid": 100, "ask": 101}
    assert buy_fill(q, "공격", bars) == 101                       # 즉시 체결
    assert buy_fill(q, "대표", bars) == 99                        # 주문 전(15:17) 저가는 무시, 마감 단일가
    assert buy_fill(q, "대표", bars.assign(low=100, close=100)) is None  # 닿기만 하면 미체결
    m = pd.DataFrame({"time": t("09:00", "09:01", "09:09", "09:10"), "open": [1000] * 4, "high": [1000, 1006, 1000, 2000],
                      "low": [990] * 4, "close": [1000, 1000, 995, 1500]})
    s = {"expected": 1000, "cur": 1000}
    assert sell_fill(s, "공격", m) == 1000                        # 시초가 1000 > 지정가 999
    assert sell_fill(s, "대표", m) == 1000                        # 장중 1006 > 1000
    assert sell_fill({"expected": 1010, "cur": 1000}, "대표", m) == 994  # 미체결 -> 09:09 종가 - 1호가
    print("selftest OK")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "picks":
        day = dt.date.today()
        while day.weekday() >= 5:
            day += dt.timedelta(days=1)
        asof, codes = picks(day)
        names = fdr.StockListing("KRX").set_index("Code").Name
        print(f"매수일 {day}, 기준 데이터 {asof}")
        print(", ".join(f"{names.get(c, c)}({c})" for c in codes[:S.K]))
    elif cmd in ("report", "selftest"):
        {"report": report, "selftest": selftest}[cmd]()
    else:
        print(f"--- {dt.datetime.now():%Y-%m-%d %H:%M} 시작", flush=True)
        run()


if __name__ == "__main__":
    main()
