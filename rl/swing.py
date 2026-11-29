"""국내 일봉 단기매매 시험(2026-11-29). python -m rl.swing
(1) 1~5일 스윙: GBM으로 종목 간 순위 예측 -> 상위 K 보유, 순위가 exit 밖으로 밀리면 교체
(2) 종가 매수 -> 다음 날 시가 매도(밤사이)

데이터: rl/data/marcap (KRX 전 종목 일별, 상폐 포함, 비수정). 전일대비 수익은 거래소 등락률(ChangesRatio, 분할 반영),
장중 = 종가/시가, 밤사이 = (1+전일대비)/(1+장중) - 1. 대상: 매일 직전 20일 평균 시총 상위 300(그 시점 정보만).
검증: 연도별 walk-forward(그 해 이전 데이터로만 학습, 라벨 겹침 h+1일 제거).

결과를 보기 전에 정한 대표 설정과 통과 기준:
  스윙 h=5, K=20, exit=60 / 밤사이 상위 K=20
  통과 = 비용 후 누적 > 0, 동일비중과 코스피보다 높음, 연도의 2/3 이상에서 동일비중 초과"""
import sys
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from rl.collect_kr_cap import EXCLUDE

TOP_N, K, EXIT = 300, 20, 60
BUY = 0.00015 + 0.0005           # 수수료 + 슬리피지 5bp
SELL = 0.00015 + 0.0005 + 0.0020  # + 거래세 0.20%
YEARS = range(2018, 2027)


def load():
    cols = ["Date", "Code", "Name", "Market", "Open", "High", "Low", "Close", "ChangesRatio", "Volume", "Amount", "Marcap"]
    m = pd.concat([pd.read_parquet(f"rl/data/marcap/marcap-{y}.parquet", columns=cols) for y in range(2015, pd.Timestamp.today().year + 1)])
    m = m[m.Market.isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"]) & m.Code.str.fullmatch(r"\d{5}0")
          & ~m.Name.str.contains(EXCLUDE)]
    wide = lambda c: m.pivot_table(index="Date", columns="Code", values=c, aggfunc="last").sort_index().astype("float32")
    cap = wide("Marcap")
    avg = cap.rolling(20, min_periods=20).mean()
    elig = avg.rank(axis=1, ascending=False) <= TOP_N
    keep = elig.columns[elig.any()]
    d = {c: wide(c)[keep] for c in ["Open", "High", "Low", "Close", "ChangesRatio", "Volume", "Amount"]}
    d["cap"], d["elig"] = cap[keep], elig[keep]
    return d


def features(d):
    cc = (d["ChangesRatio"] / 100).where(d["Close"].notna())
    traded = d["Volume"] > 0
    intra = (d["Close"] / d["Open"] - 1).where(traded & (d["Open"] > 0), 0.0)
    night = ((1 + cc) / (1 + intra) - 1).where(d["Close"].notna())
    adj = (1 + cc.fillna(0)).cumprod()
    amt = d["Amount"]
    rng = ((d["High"] - d["Low"]) / d["Close"]).where(traded)
    f = [cc, intra, night] + [adj / adj.shift(n) - 1 for n in (3, 5, 10, 20, 60, 120)] + [
        cc.rolling(20).std(), cc.rolling(5).std(), adj / adj.rolling(20).mean() - 1, adj / adj.rolling(252, min_periods=120).max() - 1,
        amt / amt.rolling(20).mean() - 1, amt.rolling(5).mean() / amt.rolling(60).mean() - 1,
        rng, rng.rolling(20).mean(), ((d["Close"] - d["Low"]) / (d["High"] - d["Low"])).where(traded),
        night.rolling(20).mean(), intra.rolling(20).mean(), np.log(d["cap"]), np.log1p(amt)]
    el = d["elig"]
    X = np.stack([x.where(el).rank(axis=1, pct=True).values.astype("float32") for x in f], -1)  # 횡단면 순위
    mkt = cc.where(el).mean(axis=1)
    X_m = np.stack([np.repeat(s.values[:, None], el.shape[1], 1) for s in
                    (mkt, mkt.rolling(5).sum(), mkt.rolling(20).sum(), mkt.rolling(20).std())], -1)
    return np.concatenate([X, X_m.astype("float32")], -1), cc, intra, night


def walk_forward(X, label, elig, dates, gap):
    """label[t,n]: 학습 목표(NaN 제외). 연도 Y 예측은 Y 첫날보다 gap일 이상 앞선 표본으로만 학습."""
    pred = np.full(label.shape, np.nan, "float32")
    y = label.where(elig).rank(axis=1, pct=True).values - 0.5
    el = elig.values
    for year in YEARS:
        test = np.where(dates.year == year)[0]
        tr = np.arange(250, test[0] - gap, 2)
        ok = el[tr] & ~np.isnan(y[tr])
        mdl = HistGradientBoostingRegressor(max_iter=150, learning_rate=0.05, max_depth=4, min_samples_leaf=500,
                                            random_state=0, early_stopping=False).fit(X[tr][ok], y[tr][ok])
        sub, m = X[test], el[test]
        p = np.full(m.shape, np.nan, "float32")
        p[m] = mdl.predict(sub[m])
        pred[test] = p
    return pred


def swing(pred, cc, tradable, start, exit_rank, cost=1.0):
    """t-1일 종가까지의 예측으로 t일 종가에 매매(하루 지연, 보수적). -> 일 수익, 일 회전율"""
    n = cc.shape[1]
    w, cash = np.zeros(n), 1.0
    rets, turn = [], []
    for t in range(start, len(cc)):
        before = w.sum() + cash
        w = w * (1 + cc[t])
        p = np.where(np.isnan(pred[t - 1]), -np.inf, pred[t - 1])
        rank = np.empty(n, int)
        rank[np.argsort(-p, kind="stable")] = np.arange(n)
        sell = (w > 0) & ((rank >= exit_rank) | ~np.isfinite(p)) & tradable[t]
        sold = w[sell].sum()
        cash += sold * (1 - SELL * cost)
        w[sell] = 0
        slots = K - int((w > 0).sum())
        bought = 0.0
        if slots > 0 and cash > 1e-9:
            cand = [i for i in np.argsort(-p)[:exit_rank]
                    if w[i] == 0 and np.isfinite(p[i]) and tradable[t, i] and cc[t, i] < 0.29][:slots]  # 상한가 매수 불가
            if cand:
                each = cash / slots
                w[cand] = each * (1 - BUY * cost)
                bought = each * len(cand)
                cash -= bought
        after = w.sum() + cash
        rets.append(after / before - 1)
        turn.append((sold + bought) / 2 / after)
    return np.array(rets), np.array(turn)


def overnight(pred, night, can_buy, start, cost=1.0):
    """t일 종가에 상위 K 매수 -> t+1 시가 매도. 수익은 t+1일에 기록."""
    rets = []
    for t in range(start - 1, len(night) - 1):
        p = np.where(np.isnan(pred[t]) | ~can_buy[t], -np.inf, pred[t])
        sel = np.argsort(-p)[:K]
        r = np.nan_to_num(night[t + 1, sel])
        rets.append(np.mean((1 - BUY * cost) * (1 + r) * (1 - SELL * cost) - 1))
    return np.array(rets)


def report(name, rets, dates, base=None, extra=""):
    s = pd.Series(rets, index=dates)
    v = (1 + s).cumprod()
    yearly = (1 + s).groupby(s.index.year).prod() - 1
    line = (f"{name:<28} 누적 {v.iloc[-1] - 1:+9.1%}  연 {v.iloc[-1] ** (252 / len(s)) - 1:+7.1%}  "
            f"샤프 {s.mean() / s.std() * np.sqrt(252):5.2f}  MDD {(v / v.cummax().clip(lower=1) - 1).min():6.1%}")
    if base is not None:
        by = (1 + pd.Series(base, index=dates)).groupby(s.index.year).prod() - 1
        line += f"  동일비중 초과 {(yearly > by).sum()}/{len(yearly)}년"
    print(line + extra, flush=True)
    return yearly


def verdict(rets, dates, ew, kospi):
    s, b = pd.Series(rets, index=dates), pd.Series(ew, index=dates)
    tot = lambda x: (1 + x).prod() - 1
    yr = lambda x: (1 + x).groupby(x.index.year).prod() - 1
    checks = {"누적>0": tot(s) > 0, "동일비중 초과": tot(s) > tot(b), "코스피 초과": tot(s) > tot(pd.Series(kospi, index=dates)),
              "연도 2/3 초과": (yr(s) > yr(b)).mean() >= 2 / 3}
    print("   판정: " + ("통과" if all(checks.values()) else "불통과") + " (" +
          ", ".join(f"{k} {'O' if v else 'X'}" for k, v in checks.items()) + ")")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    d = load()
    X, cc_df, intra, night_df = features(d)
    elig, dates = d["elig"], d["cap"].index
    start = np.where(dates.year == YEARS[0])[0][0]
    cc = np.nan_to_num(cc_df.values.astype("float64"))
    tradable = (d["Volume"].values > 0)
    can_buy = tradable & (cc < 0.29)
    test_dates = dates[start:]
    ew = np.array([cc[t][elig.values[t - 1]].mean() for t in range(start, len(dates))])
    kospi = pd.read_parquet("rl/data/kr_market.parquet").spy.reindex(dates).ffill().pct_change().fillna(0).values[start:]
    print(f"시험 {test_dates[0].date()}~{test_dates[-1].date()} ({len(test_dates)}일), 매일 시총 상위 {TOP_N}, "
          f"편도 매수 {BUY:.3%} / 매도 {SELL:.3%}\n")
    ey = report("동일비중(매일, 비용 0)", ew, test_dates)
    ky = report("코스피", kospi, test_dates, ew)

    print("\n== (1) 스윙 ==")
    lg = np.log1p(cc_df.where(cc_df > -0.99))
    cum = lg.fillna(0).cumsum()
    main_y = None
    for h in (5, 1, 3):
        label = (cum.shift(-(h + 1)) - cum.shift(-1)).where(cc_df.notna())  # t+1 종가 -> t+1+h 종가
        label.iloc[-(h + 1):] = np.nan
        pred = walk_forward(X, label, elig, dates, h + 2)
        yr = pd.Series(dates.year, index=range(len(dates)))
        ic = pd.DataFrame(pred[start:]).corrwith(label.where(elig).rank(axis=1).iloc[start:].reset_index(drop=True)
                                                 .set_axis(range(pred.shape[1]), axis=1), axis=1)
        print(f"h={h}: 순위 IC {ic.mean():+.4f}  (연도별 " +
              " ".join(f"{v:+.3f}" for v in ic.groupby(yr.iloc[start:].values).mean()) + ")")
        for ex in (EXIT, K, 150):
            r, to = swing(pred, cc, tradable, start, ex)
            tag = " [대표]" if (h, ex) == (5, EXIT) else ""
            y = report(f"  h={h} exit={ex}{tag}", r, test_dates, ew, f"  일회전 {to.mean():.1%}")
            if tag:
                main_y = y
                verdict(r, test_dates, ew, kospi)
                report("  같은 설정, 비용 0", swing(pred, cc, tradable, start, ex, 0)[0], test_dates, ew)

    print("\n== (2) 종가 매수 -> 다음 시가 매도 ==")
    night = night_df.values.astype("float64")
    allr = np.array([np.nanmean(night[t][elig.values[t - 1]]) for t in range(start, len(dates))])
    report("전 종목, 비용 0", allr, test_dates, ew)
    report("전 종목, 비용 포함", (1 - BUY) * (1 + allr) * (1 - SELL) - 1, test_dates, ew)
    pred = walk_forward(X, night_df.shift(-1), elig, dates, 2)
    r = overnight(pred, night, can_buy, start)
    on_y = report(f"GBM 상위{K} 비용 포함 [대표]", r, test_dates, ew)
    verdict(r, test_dates, ew, kospi)
    gross = overnight(pred, night, can_buy, start, 0)
    report(f"GBM 상위{K} 비용 0", gross, test_dates, ew)
    print(f"   GBM 상위{K} 하루 평균 밤사이 수익 {gross.mean():+.3%} vs 왕복비용 {BUY + SELL:.3%}")
    # 판단 시점에 당일 종가를 아직 모른다(15:20 판단) -> 전일 종가 특성만 써도 남는지 확인
    lagX = np.concatenate([X[:1], X[:-1]])
    pred = walk_forward(lagX, night_df.shift(-1), elig, dates, 2)
    report(f"전일 특성만, 상위{K} 비용 0", overnight(pred, night, can_buy, start, 0), test_dates, ew)

    print("\n== 연도별 ==")
    print(pd.DataFrame({"동일비중": ey, "코스피": ky, "스윙 대표": main_y, "밤사이 대표": on_y})
          .map(lambda v: f"{v:+.1%}").to_string())


if __name__ == "__main__":
    main()
