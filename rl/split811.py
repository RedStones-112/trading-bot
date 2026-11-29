"""8:1:1 분할 시험(2026-11-29). python -m rl.split811
현재 최고(slip e안) 설정 그대로. 학습 가능 구간(데이터 251번째 날~끝)을 날짜 기준 8:1:1로 나눔.
앞 80%로 모델 1개 학습(라벨 퍼지 12일, 재학습 없음) -- 같은 모델로 두 시험:
  A 학습-시험-공백: 바로 다음 10% 시험(마지막 10%는 안 씀)
  B 학습-공백-시험: 가운데 10%를 비우고 마지막 10% 시험(학습 후 시간이 지난 뒤 성능 = 모델 노후화 확인)
각 시험은 현금 100%에서 새로 시작. 시드 3 평균. **독립 검증 아님**(2025-07~ 홀드아웃과 겹침)."""
import os, sys
import numpy as np
import pandas as pd
import FinanceDataReader as fdr
from rl import loop as L
from rl import loop2 as M
from rl import slip as SL
from rl import swing as S
from rl.loop2_rounds import lab_ra, preds
from rl.feat1 import groups


def window(E, full, s, e):
    """[s, e) 구간만 보는 E. 시뮬레이션은 인과적이라 끝을 자르면 그 구간 결과와 같음."""
    W = dict(E)
    W.update(start=s, cc=E["cc"][:e], tradable=E["tradable"][:e], dates=E["dates"][:e],
             ew=full["ew"][s:e], kospi=full["kospi"][s:e])
    return W


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    dates = S.load()["cap"].index
    usable = dates[250:]
    n = len(usable)
    s80, s90 = usable[int(n * 0.8)], usable[int(n * 0.9)]
    L.HOLD = s80
    E = L.setup(holdout=True)
    D = E["dates"]
    i80, i90, iend = D.searchsorted(s80), D.searchsorted(s90), len(D)
    cc, el = E["cc"], E["d"]["elig"].values
    cap = np.nan_to_num(E["d"]["cap"].values.astype("float64"))
    full = {"ew": np.zeros(iend), "cw": np.zeros(iend)}
    for t in range(1, iend):
        m = el[t - 1]
        full["ew"][t] = cc[t][m].mean() if m.any() else 0
        full["cw"][t] = (cap[t - 1] * m * cc[t]).sum() / max((cap[t - 1] * m).sum(), 1)
    k = fdr.DataReader("KS11", str((s80 - pd.Timedelta(days=40)).date())).Close.reindex(D).ffill()
    full["kospi"] = k.pct_change().fillna(0).values
    print(f"학습 {usable[0].date()}~{D[i80 - 1].date()} ({i80 - 250}거래일, 퍼지 12일, 모델 1개)")
    print(f"구간2 {D[i80].date()}~{D[i90 - 1].date()} ({i90 - i80}일) | 구간3 {D[i90].date()}~{D[-1].date()} ({iend - i90}일)")
    print("독립 검증 아님(이미 본 구간과 겹침)\n")
    ci = SL.cost_inputs(E)
    G1 = groups(E)
    X = np.concatenate([E["X"], G1["회전율"], G1["주식수"]], -1)
    cache = f"rl/models/pred80_{s80:%Y%m%d}.npz"  # 80% 학습 모델 예측 저장 -> 다음 시험부터 학습 생략
    if os.path.exists(cache):
        z = np.load(cache)
        P = lambda sd: z[str(sd)]
        print(f"저장된 예측 사용(학습 생략): {cache}")
    else:
        P = preds(E, lab_ra(E), X=X)
        np.savez_compressed(cache, **{str(sd): P(sd) for sd in M.SEEDS})
    e = dict(auction=True, liq=True, cost_rank=True, cheap=True)
    for tag, s, en in (("A 학습-시험-공백 (바로 다음 10%)", i80, i90), ("B 학습-공백-시험 (마지막 10%)", i90, iend)):
        W = window(E, full, s, en)
        print(f"== {tag}: {D[s].date()}~{D[en - 1].date()} ({en - s}거래일) ==")

        def show(nm, runs):
            st = [L.stats(r, W) for r in runs]
            mean = lambda key: np.mean([x[key] for x in st])
            print(f"  {nm:<24} 누적 {mean('cum'):+7.1%} 연 {mean('ann'):+7.1%} MDD {mean('mdd'):6.1%} 샤프 {mean('sharpe'):5.2f}"
                  + (" | 시드 " + " ".join(f"{x['cum']:+.1%}" for x in st) if len(st) > 1 else ""), flush=True)

        show("코스피", [full["kospi"][s:en]])
        show("시총가중(비용 0)", [full["cw"][s:en]])
        show("동일비중(비용 0)", [full["ew"][s:en]])
        show("기준선 추정비용 1,000만", [SL.run(W, P(sd), ci, 1e7)[0] for sd in M.SEEDS])
        show("최고모델(e) 1,000만", [SL.run(W, P(sd), ci, 1e7, **e)[0] for sd in M.SEEDS])
        show("최고모델(e) 비용2배", [SL.run(W, P(sd), ci, 1e7, mult=2.0, **e)[0] for sd in M.SEEDS])
        print()
    print("시행: 평가만(설정 변경 없음, 시드 3)")


if __name__ == "__main__":
    main()
