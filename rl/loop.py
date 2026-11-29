"""단기전략 개선 루프 공통 하네스(2026-11-29, 백그라운드). python -m rl.loop <round>
선택 구간(walk-forward): 2018-01 ~ 2025-06-30. 홀드아웃(2025-07-01~)은 `final`에서 한 번만.
미래 정보: 매수 판단은 t-1일 종가까지(swing.swing은 pred[t-1]로 t 종가 매매). 비용은 swing.BUY/SELL(5bp) 기본."""
import sys
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from rl import swing as S

HOLD = pd.Timestamp("2025-07-01")
SEG = [(f"{y}-01-01", f"{y + 1}-01-01") for y in range(2018, 2025)] + [("2025-01-01", "2025-07-01")]
TRIALS = 0


def setup(holdout=False):
    d = S.load()
    if not holdout:
        d = {k: v[v.index < HOLD] for k, v in d.items()}
    X, cc_df, intra, night = S.features(d)
    dates = d["cap"].index
    start = dates.searchsorted(pd.Timestamp("2018-01-01" if not holdout else HOLD))
    cc = np.nan_to_num(cc_df.values.astype("float64"))
    el = d["elig"].values
    ew = np.array([cc[t][el[t - 1]].mean() for t in range(start, len(dates))])
    kospi = pd.read_parquet("rl/data/kr_market.parquet").spy.reindex(dates).ffill().pct_change().fillna(0).values[start:]
    return dict(d=d, X=X, cc_df=cc_df, night=night, dates=dates, start=start, cc=cc, ew=ew, kospi=kospi,
                tradable=d["Volume"].values > 0, holdout=holdout)


def fwd_label(cc_df, h):
    lg = np.log1p(cc_df.where(cc_df > -0.99))
    cum = lg.fillna(0).cumsum()
    lab = (cum.shift(-(h + 1)) - cum.shift(-1)).where(cc_df.notna())
    lab.iloc[-(h + 1):] = np.nan
    return lab


def wf(E, label, gap, X=None, rank=True, params=None):
    """구간별로 그 이전 데이터(gap일 퍼지)만 학습. 홀드아웃이면 단일 구간."""
    X = E["X"] if X is None else X
    dates, el = E["dates"], E["d"]["elig"].values
    y = (label.where(E["d"]["elig"]).rank(axis=1, pct=True).values - 0.5) if rank else label.where(E["d"]["elig"]).values
    segs = [(HOLD, dates[-1] + pd.Timedelta(days=1))] if E["holdout"] else [(pd.Timestamp(a), pd.Timestamp(b)) for a, b in SEG]
    pred = np.full(label.shape, np.nan, "float32")
    p = dict(max_iter=150, learning_rate=0.05, max_depth=4, min_samples_leaf=500, random_state=0, early_stopping=False)
    p.update(params or {})
    for a, b in segs:
        test = np.where((dates >= a) & (dates < b))[0]
        if not len(test):
            continue
        tr = np.arange(250, test[0] - gap, 2)
        ok = el[tr] & ~np.isnan(y[tr])
        mdl = HistGradientBoostingRegressor(**p).fit(X[tr][ok], y[tr][ok])
        m = el[test]
        out = np.full(m.shape, np.nan, "float32")
        out[m] = mdl.predict(X[test][m])
        pred[test] = out
    return pred


def cost(slip_bp):
    S.BUY, S.SELL = 0.00015 + slip_bp / 1e4, 0.00015 + slip_bp / 1e4 + 0.0020


def stats(rets, E):
    dates = E["dates"][E["start"]:]
    s, b, k = (pd.Series(x, index=dates) for x in (rets, E["ew"], E["kospi"]))
    v = (1 + s).cumprod()
    yr = lambda x: (1 + x).groupby(x.index.year).prod() - 1
    tot = lambda x: (1 + x).prod() - 1
    return dict(cum=tot(s), ann=v.iloc[-1] ** (252 / len(s)) - 1, mdd=(v / v.cummax().clip(lower=1) - 1).min(),
                sharpe=s.mean() / s.std() * np.sqrt(252) if s.std() > 0 else 0, kospi=tot(k), ew=tot(b),
                yr_win=(yr(s) > yr(b)).sum(), n_yr=len(yr(s)), yearly=yr(s))


def line(name, rets, E, extra=""):
    global TRIALS
    TRIALS += 1
    r = stats(rets, E)
    print(f"{name:<34} 누적 {r['cum']:+8.1%} 연 {r['ann']:+6.1%} MDD {r['mdd']:6.1%} 샤프 {r['sharpe']:5.2f} "
          f"동일비중초과 {r['yr_win']}/{r['n_yr']}년{extra}", flush=True)
    return r


def verdict(r5, r10):
    c = {"누적>0": r5["cum"] > 0, "코스피 초과": r5["cum"] > r5["kospi"], "동일비중 초과": r5["cum"] > r5["ew"],
         "연도 2/3": r5["yr_win"] >= 2 / 3 * r5["n_yr"], "10bp 손실 아님": r10["cum"] >= 0}
    return ("통과" if all(c.values()) else "불통과") + " (" + ", ".join(f"{k} {'O' if v else 'X'}" for k, v in c.items()) + ")"


def header(E):
    dates = E["dates"][E["start"]:]
    r = stats(E["ew"], E)
    print(f"구간 {dates[0].date()}~{dates[-1].date()} ({len(dates)}일) | 동일비중 {r['ew']:+.1%} | 코스피 {r['kospi']:+.1%}")


def swing_run(E, pred, exit_rank, k=None, gate=None, slip=5, cost_mult=1.0):
    """gate[t]: False면 t일 신규 매수 금지(보유분은 유지)."""
    cost(slip)
    if k:
        S.K = k
    p = pred
    if gate is not None:
        p = pred.copy()
    if gate is None:
        r, to = S.swing(pred, E["cc"], E["tradable"], E["start"], exit_rank, cost_mult)
    else:
        r, to = swing_gated(pred, E, exit_rank, gate, cost_mult)
    S.K = 20
    cost(5)
    return r, to


def swing_gated(pred, E, exit_rank, gate, cost_mult=1.0):
    """S.swing 복제 + 매수 금지일 + 금지일엔 보유 전량 현금화 옵션 없음(보유 유지)."""
    cc, tradable, start = E["cc"], E["tradable"], E["start"]
    n = cc.shape[1]
    w, cash, rets, turn = np.zeros(n), 1.0, [], []
    for t in range(start, len(cc)):
        before = w.sum() + cash
        w = w * (1 + cc[t])
        p = np.where(np.isnan(pred[t - 1]), -np.inf, pred[t - 1])
        rank = np.empty(n, int)
        rank[np.argsort(-p, kind="stable")] = np.arange(n)
        if gate[t] == 2:  # 매매 없는 날
            sell = np.zeros(n, bool)
        elif gate[t] == -1:  # 전량 매도
            sell = (w > 0) & tradable[t]
        else:
            sell = (w > 0) & ((rank >= exit_rank) | ~np.isfinite(p)) & tradable[t]
        sold = w[sell].sum()
        cash += sold * (1 - S.SELL * cost_mult)
        w[sell] = 0
        bought = 0.0
        slots = S.K - int((w > 0).sum())
        if gate[t] == 1 and slots > 0 and cash > 1e-9:
            cand = [i for i in np.argsort(-p)[:exit_rank]
                    if w[i] == 0 and np.isfinite(p[i]) and tradable[t, i] and cc[t, i] < 0.29][:slots]
            if cand:
                each = cash / slots
                w[cand] = each * (1 - S.BUY * cost_mult)
                bought = each * len(cand)
                cash -= bought
        after = w.sum() + cash
        rets.append(after / before - 1)
        turn.append((sold + bought) / 2 / after)
    return np.array(rets), np.array(turn)
