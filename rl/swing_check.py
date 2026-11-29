"""swing.py 밤사이 결과 견고성 점검(2026-11-29). python -m rl.swing_check"""
import sys
import numpy as np
import pandas as pd
from rl import swing as S


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    d = S.load()
    X, cc_df, intra, night_df = S.features(d)
    elig, dates = d["elig"], d["cap"].index
    start = np.where(dates.year == S.YEARS[0])[0][0]
    test_dates = dates[start:]
    cc = np.nan_to_num(cc_df.values.astype("float64"))
    night = night_df.values.astype("float64")
    can_buy = (d["Volume"].values > 0) & (cc < 0.29)
    ew = np.array([cc[t][elig.values[t - 1]].mean() for t in range(start, len(dates))])
    el_night = night[start:][elig.values[start - 1:-1]]
    print(f"대상 종목 밤사이 |수익|>30% 건수: {(np.abs(el_night) > 0.30).sum()} / {len(el_night)}")
    label = night_df.shift(-1)
    for name, Xv in (("당일 종가 특성", X), ("전일 특성만", np.concatenate([X[:1], X[:-1]]))):
        pred = S.walk_forward(Xv, label, elig, dates, 2)
        print(f"\n== {name} ==")
        for slip in (0, 5, 10, 20):
            S.BUY, S.SELL = 0.00015 + slip / 1e4, 0.00015 + slip / 1e4 + 0.0020
            S.report(f"슬리피지 편도 {slip}bp", S.overnight(pred, night, can_buy, start), test_dates, ew)
        clipped = np.clip(night, -0.30, 0.10)  # 큰 상승 갭(+10% 초과)의 이익을 잘라냄
        S.BUY, S.SELL = 0.00065, 0.00265
        S.report("5bp, 갭상승 +10% 상한", S.overnight(pred, clipped, can_buy, start), test_dates, ew)
        g = S.overnight(pred, night, can_buy, start, 0)
        print("   연도별 하루 평균(비용 0): " + " ".join(
            f"{y}:{v:+.3%}" for y, v in pd.Series(g, index=test_dates).groupby(test_dates.year).mean().items()))
    # 마지막 예측일에 무엇을 고르는지 성격 확인
    pred = S.walk_forward(X, label, elig, dates, 2)
    sel = []
    for t in range(start - 1, len(dates) - 1):
        p = np.where(np.isnan(pred[t]) | ~can_buy[t], -np.inf, pred[t])
        i = np.argsort(-p)[:S.K]
        rng = d["High"].values[t, i] - d["Low"].values[t, i]
        sel.append((np.mean(cc[t, i]), np.mean((d["Close"].values[t, i] - d["Low"].values[t, i]) / np.where(rng > 0, rng, np.nan)),
                    np.median(d["Amount"].values[t, i]), np.mean(d["Close"].values[t, i])))
    a = np.nanmean(np.array(sel), 0)
    print(f"\n선택 종목 평균: 당일 등락 {a[0]:+.2%}, 종가의 당일 고저 위치 {a[1]:.2f}(0=저가,1=고가), "
          f"거래대금 중앙 {a[2] / 1e8:,.0f}억원, 주가 {a[3]:,.0f}원")


if __name__ == "__main__":
    main()
