"""8:2 분할 시험(2026-11-29). python -m rl.split82
현재 최고(slip e안) 설정 그대로. 학습 가능 구간(데이터 251번째 날~끝)을 날짜 기준 8:2로 나눔:
앞 80%로 모델 1개 학습(라벨 퍼지 12일, 재학습 없음), 뒤 20%를 시험. 시드 3 평균.
**독립 검증 아님**: 시험 구간이 2025-07~ 홀드아웃·최근 1년 시험과 겹침."""
import sys
import numpy as np
import pandas as pd
import FinanceDataReader as fdr
from rl import loop as L
from rl import loop2 as M
from rl import slip as SL
from rl import swing as S
from rl.loop2_rounds import lab_ra, preds
from rl.feat1 import groups


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    dates = S.load()["cap"].index
    usable = dates[250:]
    split = usable[int(len(usable) * 0.8)]
    L.HOLD = split
    E = L.setup(holdout=True)
    td = E["dates"][E["start"]:]
    k = fdr.DataReader("KS11", str((split - pd.Timedelta(days=40)).date())).Close.reindex(E["dates"]).ffill()
    E["kospi"] = k.pct_change().fillna(0).values[E["start"]:]
    cc, el = E["cc"], E["d"]["elig"].values
    cap = np.nan_to_num(E["d"]["cap"].values.astype("float64"))
    cw = np.array([(cap[t - 1] * el[t - 1] * cc[t]).sum() / (cap[t - 1] * el[t - 1]).sum() for t in range(E["start"], len(cc))])
    print(f"학습 {usable[0].date()}~{split.date()} 이전 ({E['start'] - 250}거래일, 퍼지 12일) | "
          f"시험 {td[0].date()}~{td[-1].date()} ({len(td)}거래일) | 독립 검증 아님")
    ci = SL.cost_inputs(E)
    G1 = groups(E)
    X = np.concatenate([E["X"], G1["회전율"], G1["주식수"]], -1)
    P = preds(E, lab_ra(E), X=X)
    yearly = {}

    def show(nm, runs):
        st = [L.stats(r, E) for r in runs]
        mean = lambda key: np.mean([s[key] for s in st])
        print(f"{nm:<26} 누적 {mean('cum'):+7.1%} 연 {mean('ann'):+7.1%} MDD {mean('mdd'):6.1%} 샤프 {mean('sharpe'):5.2f} | 시드 "
              + " ".join(f"{s['cum']:+.1%}" for s in st), flush=True)
        yearly[nm] = pd.concat([s["yearly"] for s in st], axis=1).mean(1)

    for nm, r in (("코스피", E["kospi"]), ("시총가중(비용 0)", cw), ("동일비중(비용 0)", E["ew"])):
        show(nm, [r])
    e = dict(auction=True, liq=True, cost_rank=True, cheap=True)
    show("기준선 추정비용 1,000만", [SL.run(E, P(sd), ci, 1e7)[0] for sd in M.SEEDS])
    show("최고모델(e) 1,000만", [SL.run(E, P(sd), ci, 1e7, **e)[0] for sd in M.SEEDS])
    show("최고모델(e) 1,000만 비용2배", [SL.run(E, P(sd), ci, 1e7, mult=2.0, **e)[0] for sd in M.SEEDS])
    show("최고모델(e) 2,000만", [SL.run(E, P(sd), ci, 2e7, **e)[0] for sd in M.SEEDS])
    print("\n연도별(시드 평균, 첫·끝 해는 부분 연도):")
    print(pd.DataFrame(yearly).map(lambda v: f"{v:+.1%}").to_string())
    print("시행: 평가만(설정 변경 없음, 시드 3)")


if __name__ == "__main__":
    main()
