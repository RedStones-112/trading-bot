"""입력 특성 추가 시험 1단계(2026-11-29). python -m rl.feat1
기준 = loop2_best.json(r05: 위험조정 h10, exit150, K20). 묶음 1회 + 그룹별 ablation 3회, 파라미터 탐색 없음.
그룹(모두 t일까지 확정 정보, 시총 상위 300 안에서 횡단면 순위):
  회전율: Amount/Marcap 당일, 5일·20일 평균, 당일/20일 평균
  주식수: Stocks 20/60/250일 변화율(증가 = 희석)
  업종:   업종 평균 5/20일 수익, 종목 - 업종 평균(5/20일). 업종 = FDR KRX-DESC Industry, 없으면 KRX-DELISTING Industry,
          그래도 없으면 '미분류' 그룹."""
import json, sys
import numpy as np
import pandas as pd
import FinanceDataReader as fdr
from rl import loop as L
from rl import loop2 as M
from rl.loop2_rounds import lab_ra, preds
from rl.collect_kr_cap import EXCLUDE


def industries(codes):
    desc = fdr.StockListing("KRX-DESC").set_index("Code").Industry
    dl = fdr.StockListing("KRX-DELISTING")
    dl = dl.dropna(subset=["Industry"]).drop_duplicates("Symbol", keep="last").set_index("Symbol").Industry
    ind = pd.Series({c: desc.get(c) if pd.notna(desc.get(c)) else dl.get(c) for c in codes})
    return ind.where(ind.notna(), "미분류")


def groups(E):
    d, el = E["d"], E["d"]["elig"]
    idx, cols = d["cap"].index, d["cap"].columns
    m = pd.concat([pd.read_parquet(f"rl/data/marcap/marcap-{y}.parquet", columns=["Date", "Code", "Name", "Market", "Stocks"])
                   for y in range(2015, pd.Timestamp.today().year + 1)])
    m = m[m.Market.isin(["KOSPI", "KOSDAQ", "KOSDAQ GLOBAL"]) & m.Code.isin(cols) & ~m.Name.str.contains(EXCLUDE)]
    stocks = m.pivot_table(index="Date", columns="Code", values="Stocks", aggfunc="last").reindex(index=idx, columns=cols)
    stocks = stocks.where(stocks > 0).ffill(limit=5)
    to = (d["Amount"] / d["cap"]).where(d["Volume"] > 0)
    cc = E["cc_df"]
    adj = (1 + cc.fillna(0)).cumprod()
    r5, r20 = adj / adj.shift(5) - 1, adj / adj.shift(20) - 1
    ind = industries(cols)
    w = el.values.sum(0)
    print(f"업종 미분류: 종목 {(ind == '미분류').mean():.1%} ({(ind == '미분류').sum()}/{len(ind)}), "
          f"순위권 종목-일 가중 {(w * (ind == '미분류').values).sum() / w.sum():.1%}, 업종 수 {ind.nunique()}")

    def ind_mean(x):
        x = x.where(el)
        g = x.T.groupby(ind.values).transform("mean").T  # 같은 날 같은 업종 평균
        return g

    i5, i20 = ind_mean(r5), ind_mean(r20)
    G = {"회전율": [to, to.rolling(5).mean(), to.rolling(20).mean(), to / to.rolling(20).mean()],
         "주식수": [stocks / stocks.shift(n) - 1 for n in (20, 60, 250)],
         "업종": [i5, i20, r5 - i5, r20 - i20]}
    rk = lambda x: x.where(el).rank(axis=1, pct=True).values.astype("float32")
    return {k: np.stack([rk(x) for x in v], -1) for k, v in G.items()}


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    E = L.setup()
    L.header(E)
    best = json.load(open(M.BEST, encoding="utf-8"))
    b = best["m"]
    print(f"기준(최고) {best['name']}: 누적 {b['cum']:+.1%} 10bp {b['cum10']:+.1%} MDD {b['mdd']:.1%}")
    G = groups(E)
    lab = lab_ra(E)
    variants = {"전체 추가": list(G)} | {f"{g} 제외": [x for x in G if x != g] for g in G}
    res = {}
    for nm, gs in variants.items():
        X = np.concatenate([E["X"]] + [G[g] for g in gs], -1)
        m = M.evaluate(E, nm, preds(E, lab, X=X), 12)
        ok = m["cum"] > b["cum"] and m["cum10"] >= b["cum10"] and m["mdd"] >= b["mdd"] - 0.05
        print(f"   vs 최고 누적 {m['cum'] - b['cum']:+.1%}p, 10bp {m['cum10'] - b['cum10']:+.1%}p, MDD {m['mdd'] - b['mdd']:+.1%}p "
              f"-> {'개선' if ok else '기각'}", flush=True)
        res[nm] = (m, ok)
    full = res["전체 추가"][0]["cum"]
    print("\nablation(그룹 기여 = 전체 추가 누적 - 그 그룹 뺀 누적):")
    for g in G:
        print(f"  {g}: {full - res[f'{g} 제외'][0]['cum']:+.1%}p")
    win = [(m["cum"], nm, m) for nm, (m, ok) in res.items() if ok]
    if win:
        _, nm, m = max(win)
        json.dump({"name": f"r05+특성({nm})", "m": m, "spec": f"risk-adj h10 x150 K20 + groups {variants[nm]}"},
                  open(M.BEST, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"새 최고: {nm}")
    else:
        print("새 최고 없음 -- r05 유지")
    print(f"이번 실행 시행 수(시드 포함): {M.TRIALS[0]}")


if __name__ == "__main__":
    main()
