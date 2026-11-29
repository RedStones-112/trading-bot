"""슬리피지 대책 시험(2026-11-29). python -m rl.slip
현재 최고(feat1 '업종 제외': 위험조정 h10, exit150, K20, 기존 특성 + 회전율 + 주식수)를 종목·일별 추정 비용으로 재측정.
편도 슬리피지 = max(반 호가단위/가격, 반스프레드) + 충격,  충격 = 0.1 x sqrt(주문금액 / 20일 평균 거래대금)
  반스프레드: Abdi-Ranaldo(2017) 2일 추정 s^2 = 4(c_t - eta_t)(c_t - eta_t+1), c=log 종가, eta=log((고+저)/2),
             20일 평균 후 max(0) -> sqrt -> /2. t-1일까지 확정된 값만(eta_t+1이 필요하므로 t-1일 기준 마지막 표본은 t-2일).
  호가단위: KRX 표(2023-01-25 개편 전 코스피/코스닥 구분, 이후 통합), 가격 = t-1 종가(비수정).
  수수료 0.015% 양방향, 거래세 0.20% 매도(이전 시험과 동일). 계좌 1,000만원 / 2,000만원.
대책(설정 고정): a 종가 단일가(스프레드 없음, 반틱 + 충격), b 추정 왕복비용 하위 80%만 매수 후보,
  c 점수 순위 - 0.2 x 비용 순위, d 주가 2,000원 미만 제외, e = a+b+c+d. 스트레스: 슬리피지·충격 2배."""
import json, sys
import numpy as np
import pandas as pd
from rl import loop as L
from rl import loop2 as M
from rl import swing as S
from rl.loop2_rounds import lab_ra, preds
from rl.feat1 import groups

FEE, TAX = 0.00015, 0.0020
TICK_CHANGE = pd.Timestamp("2023-01-25")


def tick_size(price, kosdaq, new):
    p = price
    if new:
        edges, ticks = [2000, 5000, 20000, 50000, 200000, 500000], [1, 5, 10, 50, 100, 500, 1000]
        return np.select([p < e for e in edges], ticks[:-1], ticks[-1])
    edges, ticks = [1000, 5000, 10000, 50000, 100000, 500000], [1, 5, 10, 50, 100, 500, 1000]
    t = np.select([p < e for e in edges], ticks[:-1], ticks[-1])
    return np.where(kosdaq & (p >= 50000), 100, t)


def cost_inputs(E):
    d = E["d"]
    idx, cols = d["cap"].index, d["cap"].columns
    mk = pd.concat([pd.read_parquet(f"rl/data/marcap/marcap-{y}.parquet", columns=["Code", "Market"])
                    for y in range(2015, pd.Timestamp.today().year + 1)]).drop_duplicates("Code", keep="last").set_index("Code").Market
    kosdaq = np.array([str(mk.get(c, "KOSPI")).startswith("KOSDAQ") for c in cols])
    H, Lo, C = (d[k].where(d["Volume"] > 0) for k in ("High", "Low", "Close"))
    c, eta = np.log(C), np.log((H + Lo) / 2)
    s2 = 4 * (c - eta) * (c - eta.shift(-1))          # 날짜 t'의 표본, t'+1에 확정
    s2 = s2.shift(1)                                   # 확정된 날로 이동
    half = np.sqrt(s2.rolling(20, min_periods=10).mean().clip(lower=0)) / 2
    half = half.shift(1).clip(upper=0.05)              # t일 매매에 t-1까지 정보
    px = d["Close"].ffill().shift(1)
    new = (idx >= TICK_CHANGE)[:, None]
    tk = np.where(new, tick_size(px.values, kosdaq[None, :], True), tick_size(px.values, kosdaq[None, :], False))
    halftick = (tk / 2) / px.values
    adv = d["Amount"].rolling(20, min_periods=5).mean().shift(1).values
    return dict(half=np.nan_to_num(half.values, nan=0.01), halftick=np.nan_to_num(halftick, nan=0.01),
                adv=np.nan_to_num(adv, nan=0.0), px=np.nan_to_num(px.values, nan=0.0))


def slip_cost(ci, t, i, krw, auction, mult):
    spread = ci["halftick"][t, i] if auction else max(ci["halftick"][t, i], ci["half"][t, i])
    adv = ci["adv"][t, i]
    impact = 0.1 * np.sqrt(krw / adv) if adv > 0 else 0.05
    return mult * (spread + min(impact, 0.05))


def run(E, pred, ci, account, auction=False, liq=False, cost_rank=False, cheap=False, mult=1.0, k=20, exit_rank=150):
    cc, tradable, start = E["cc"], E["tradable"], E["start"]
    n = cc.shape[1]
    w, cash = np.zeros(n), 1.0
    rets, turn, costs, notional = [], [], 0.0, 0.0
    el = E["d"]["elig"].values
    for t in range(start, len(cc)):
        before = w.sum() + cash
        w = w * (1 + cc[t])
        p = pred[t - 1].astype("float64")
        p = np.where(np.isnan(p), -np.inf, p)
        if cost_rank or liq:
            krw_est = account * before / k
            spread = ci["halftick"][t] if auction else np.maximum(ci["halftick"][t], ci["half"][t])
            adv = ci["adv"][t]
            imp = np.where(adv > 0, np.minimum(0.1 * np.sqrt(krw_est / np.where(adv > 0, adv, 1)), 0.05), 0.05)
            rt = np.where(el[t - 1], 2 * (spread + imp), np.nan)
        if cost_rank:
            fin = np.isfinite(p)
            pr = pd.Series(np.where(fin, p, np.nan)).rank(pct=True).values
            cr = pd.Series(np.where(fin, rt, np.nan)).rank(pct=True).values
            p = np.where(fin, pr - 0.2 * np.nan_to_num(cr, nan=1.0), -np.inf)
        order = np.argsort(-p, kind="stable")
        rank = np.empty(n, int)
        rank[order] = np.arange(n)
        sell = (w > 0) & ((rank >= exit_rank) | ~np.isfinite(p)) & tradable[t]
        sold_net = 0.0
        sold = w[sell].sum()
        for i in np.where(sell)[0]:
            c = slip_cost(ci, t, i, account * w[i], auction, mult)
            sold_net += w[i] * (1 - c - FEE - TAX)
            costs += w[i] * c; notional += w[i]
        cash += sold_net
        w[sell] = 0
        slots = k - int((w > 0).sum())
        bought = 0.0
        if slots > 0 and cash > 1e-9:
            ok = np.isfinite(p) & tradable[t] & (cc[t] < 0.29)
            if liq:
                thr = np.nanpercentile(rt[np.isfinite(rt)], 80)
                ok &= np.nan_to_num(rt, nan=np.inf) <= thr
            if cheap:
                ok &= ci["px"][t] >= 2000
            cand = [i for i in order[:exit_rank] if w[i] == 0 and ok[i]][:slots]
            each = cash / slots
            for i in cand:
                c = slip_cost(ci, t, i, account * each, auction, mult)
                w[i] = each * (1 - c - FEE)
                costs += each * c; notional += each
            bought = each * len(cand)
            cash -= bought
        after = w.sum() + cash
        rets.append(after / before - 1)
        turn.append((sold + bought) / 2 / after)
    return np.array(rets), float(np.mean(turn)), costs / notional * 1e4 if notional else 0.0


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    E = L.setup()
    L.header(E)
    ci = cost_inputs(E)
    el = E["d"]["elig"].values[E["start"]:]
    sl = np.maximum(ci["halftick"], ci["half"])[E["start"]:][el]
    ht, hs = ci["halftick"][E["start"]:][el], ci["half"][E["start"]:][el]
    print(f"추정 편도 스프레드 비용(충격 제외, 순위권 종목-일): 중앙 {np.median(sl) * 1e4:.1f}bp, 상위10% {np.percentile(sl, 90) * 1e4:.1f}bp, "
          f"평균 {sl.mean() * 1e4:.1f}bp | 반틱 중앙 {np.median(ht) * 1e4:.1f}bp, AR 반스프레드 중앙 {np.median(hs) * 1e4:.1f}bp "
          f"(AR이 0으로 잘린 비율 {np.mean(hs == 0):.0%})")
    adv = ci["adv"][E["start"]:][el]
    for acct in (1e7, 2e7):
        imp = 0.1 * np.sqrt(acct / 20 / adv[adv > 0])
        print(f"충격(계좌 {acct / 1e4:,.0f}만원, 1/20 주문): 중앙 {np.median(imp) * 1e4:.1f}bp, 상위10% {np.percentile(imp, 90) * 1e4:.1f}bp")
    G1 = groups(E)
    X = np.concatenate([E["X"], G1["회전율"], G1["주식수"]], -1)
    P = preds(E, lab_ra(E), X=X)
    conds = {"기준선(추정비용)": {}, "a 종가 단일가": dict(auction=True), "b 유동성 하위80%": dict(liq=True),
             "c 비용반영 순위": dict(cost_rank=True), "d 2천원 미만 제외": dict(cheap=True),
             "e a+b+c+d": dict(auction=True, liq=True, cost_rank=True, cheap=True)}
    out = {}
    for acct in (1e7, 2e7):
        print(f"\n== 계좌 {acct / 1e4:,.0f}만원 ==")
        for nm, kw in conds.items():
            r = {}
            for mult in (1.0, 2.0):
                ms = []
                for sd in M.SEEDS:
                    rets, to, bp = run(E, P(sd), ci, acct, mult=mult, **kw)
                    st = L.stats(rets, E)
                    ms.append((st["cum"], st["ann"], st["mdd"], bp, to))
                r[mult] = np.mean(ms, 0), [m[0] for m in ms]
            (cum, ann, mdd, bp, to), seeds = r[1.0]
            cum2 = r[2.0][0][0]
            out[(acct, nm)] = (cum, cum2, mdd)
            b = out.get((acct, "기준선(추정비용)"))
            vs = "" if nm.startswith("기준선") else f"  기준선 대비 누적 {cum - b[0]:+.1%}p, 2배 {cum2 - b[1]:+.1%}p, MDD {mdd - b[2]:+.1%}p"
            print(f"{nm:<16} 누적 {cum:+7.1%} 연 {ann:+6.1%} MDD {mdd:6.1%} 편도 {bp:5.1f}bp 일회전 {to:.1%} | 비용2배 {cum2:+7.1%}"
                  f" | 시드 {' '.join(f'{x:+.0%}' for x in seeds)}{vs}", flush=True)
    M.TRIALS[0] = len(conds) * len(M.SEEDS)
    b, e = out[(1e7, "기준선(추정비용)")], out[(1e7, "e a+b+c+d")]
    ok = e[0] > b[0] and e[1] >= b[1] and e[2] >= b[2] - 0.05
    print(f"\n판정(계좌 1,000만원, 기준선 대비 결합안): {'개선 -> 새 최고' if ok else '기각'}")
    if ok:
        best = json.load(open(M.BEST, encoding="utf-8"))
        json.dump({"name": best["name"] + " + 슬리피지 대책 e", "m": {"cum": e[0], "cum_cost2x": e[1], "mdd": e[2], "cost_model": "추정비용 1,000만원"},
                   "spec": best["spec"] + " + auction+liq80+cost_rank0.2+price>=2000", "prev": best},
                  open(M.BEST, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"이번 실행 시행 수(조건 x 시드): {M.TRIALS[0]}")


if __name__ == "__main__":
    main()
