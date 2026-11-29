"""최근 1년 시험(2026-11-29). python -m rl.recent1y
현재 최고(slip e안) 설정 그대로. 시험 2025-11-24~데이터 끝, 학습은 2025-11-24 이전(라벨 퍼지 12일), 시드 3.
**독립 검증 아님**: 2025-07~ 홀드아웃과 겹쳐 이미 두 번 본 구간."""
import sys
import numpy as np
import pandas as pd
import FinanceDataReader as fdr
from rl import loop as L
from rl import loop2 as M
from rl import slip as SL
from rl.loop2_rounds import lab_ra, preds
from rl.feat1 import groups

START = pd.Timestamp("2025-11-24")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    L.HOLD = START
    E = L.setup(holdout=True)
    dates = E["dates"][E["start"]:]
    k = fdr.DataReader("KS11", "2025-10-01").Close.reindex(E["dates"]).ffill()
    E["kospi"] = k.pct_change().fillna(0).values[E["start"]:]
    cc, el = E["cc"], E["d"]["elig"].values
    cap = np.nan_to_num(E["d"]["cap"].values.astype("float64"))
    cw = np.array([(cap[t - 1] * el[t - 1] * cc[t]).sum() / (cap[t - 1] * el[t - 1]).sum() for t in range(E["start"], len(cc))])
    print(f"시험 {dates[0].date()}~{dates[-1].date()} ({len(dates)}거래일), 학습 ~{START.date()} 이전 | 독립 검증 아님(이미 두 번 본 구간)")
    ci = SL.cost_inputs(E)
    G1 = groups(E)
    X = np.concatenate([E["X"], G1["회전율"], G1["주식수"]], -1)
    P = preds(E, lab_ra(E), X=X)
    E_ = dict(E)
    monthly = {}

    def show(nm, runs):
        st = [L.stats(r, E) for r in runs]
        mean = lambda key: np.mean([s[key] for s in st])
        print(f"{nm:<30} 누적 {mean('cum'):+7.1%} 연 {mean('ann'):+7.1%} MDD {mean('mdd'):6.1%} | 시드 "
              + " ".join(f"{s['cum']:+.1%}" for s in st), flush=True)
        monthly[nm] = pd.concat([(1 + pd.Series(r, index=dates)).resample("ME").prod() - 1 for r in runs], axis=1).mean(1)
        return mean("cum")

    for nm, r in (("동일비중(비용 0)", E["ew"]), ("시총가중(비용 0)", cw), ("코스피", E["kospi"])):
        show(nm, [r])
    show("고정 5bp(대책 없음)", [M.sim(E, P(sd))[0] for sd in M.SEEDS])
    for acct in (1e7, 2e7):
        a = f"{acct / 1e4:,.0f}만"
        for mult in (1.0, 2.0):
            tag = "" if mult == 1 else " 비용2배"
            show(f"기준선 추정비용 {a}{tag}", [SL.run(E, P(sd), ci, acct, mult=mult)[0] for sd in M.SEEDS])
            show(f"e안 추정비용 {a}{tag}", [SL.run(E, P(sd), ci, acct, mult=mult, auction=True, liq=True, cost_rank=True, cheap=True)[0]
                                        for sd in M.SEEDS])
    print("\n월별 수익(시드 평균):")
    keep = ["동일비중(비용 0)", "시총가중(비용 0)", "코스피", "고정 5bp(대책 없음)", "기준선 추정비용 1,000만", "e안 추정비용 1,000만", "e안 추정비용 2,000만"]
    tab = pd.DataFrame({k: monthly[k] for k in keep})
    tab.index = tab.index.strftime("%Y-%m")
    print(tab.map(lambda v: f"{v:+.1%}").to_string())
    print(f"시행: 평가만(학습 시드 3, 설정 변경 없음)")


if __name__ == "__main__":
    main()
