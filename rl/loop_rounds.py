"""개선 루프 회전별 실행. python -m rl.loop_rounds r01 > rl/models/loop_r01.txt"""
import sys
import numpy as np
import pandas as pd
from rl import loop as L
from rl import swing as S


def r01(E):
    """기준선: swing h=5 exit=60, 밤사이(전일 특성) 상위20 -- 비용 진단"""
    lab = L.fwd_label(E["cc_df"], 5)
    pred = L.wf(E, lab, 7)
    for slip in (0, 5, 10):
        r, to = L.swing_run(E, pred, 60, slip=slip)
        L.line(f"swing h5 exit60 slip{slip}", r, E, f" 일회전 {to.mean():.1%}")
    r, to = L.swing_run(E, pred, 60, cost_mult=0)
    L.line("swing h5 exit60 비용0", r, E)
    print(f"  연간 비용 추정 = 일회전 {to.mean():.1%} x 2 x 편도평균 {(S.BUY + S.SELL) / 2:.3%} x 252 = "
          f"{to.mean() * 2 * (S.BUY + S.SELL) / 2 * 252:.1%}/년")
    lag = np.concatenate([E["X"][:1], E["X"][:-1]])
    pn = L.wf(E, E["night"].shift(-1), 2, X=lag)
    night = E["night"].values.astype("float64")
    can = E["tradable"] & (E["cc"] < 0.29)
    for slip in (0, 5, 10):
        L.cost(slip)
        L.line(f"밤사이 전일특성 slip{slip}", S.overnight(pn, night, can, E["start"]), E)
    L.cost(5)


def r02(E):
    """회전율 억제: 예측기간 h 10/20 + 넓은 유지 구간(exit 100/150)"""
    for h in (10, 20):
        pred = L.wf(E, L.fwd_label(E["cc_df"], h), h + 2)
        for ex in (100, 150):
            r, to = L.swing_run(E, pred, ex)
            r5 = L.line(f"h{h} exit{ex} slip5", r, E, f" 일회전 {to.mean():.1%}")
            r10 = L.line(f"h{h} exit{ex} slip10", L.swing_run(E, pred, ex, slip=10)[0], E)
            print("   ", L.verdict(r5, r10))


def preds(E, hs=(5, 10, 20)):
    return {h: L.wf(E, L.fwd_label(E["cc_df"], h), h + 2) for h in hs}


def yearly(E, rows):
    ew = L.stats(E["ew"], E)["yearly"]
    print(pd.DataFrame({"동일비중": ew, **{k: L.stats(v, E)["yearly"] for k, v in rows.items()}}).map(lambda v: f"{v:+.1%}").to_string())


def r03(E):
    """앙상블: h5/10/20 순위 예측 평균(잡음 감소), exit 100/150. 비교용 r02 최선(h10 exit150) 연도별 포함"""
    P = preds(E)
    ens = np.nanmean(np.stack([P[h] for h in P]), 0)
    best = L.swing_run(E, P[10], 150)[0]
    rows = {"r02 h10x150": best}
    for ex in (100, 150):
        r, to = L.swing_run(E, ens, ex)
        r5 = L.line(f"앙상블 exit{ex} slip5", r, E, f" 일회전 {to.mean():.1%}")
        r10 = L.line(f"앙상블 exit{ex} slip10", L.swing_run(E, ens, ex, slip=10)[0], E)
        print("   ", L.verdict(r5, r10))
        rows[f"앙상블 x{ex}"] = r
    yearly(E, rows)


def mkt_gate(E, ma, mode):
    """t-1일까지의 시총상위300 동일비중 지수가 ma일 이평 아래면 mode(0=신규매수 중지, -1=전량 매도), 위면 1."""
    el = E["d"]["elig"]
    idx = (1 + E["cc_df"].where(el).mean(axis=1).fillna(0)).cumprod()
    below = (idx < idx.rolling(ma).mean()).shift(1, fill_value=False).values
    return np.where(below, mode, 1)


def r04(E):
    """시장 상태 필터(2022 하락장/MDD 겨냥): h10 exit150 + 지수 < MA(60/120)면 매수중지 또는 전량매도"""
    pred = L.wf(E, L.fwd_label(E["cc_df"], 10), 12)
    rows = {"r02 h10x150": L.swing_run(E, pred, 150)[0]}
    for ma in (60, 120):
        for mode, nm in ((0, "매수중지"), (-1, "전량매도")):
            g = mkt_gate(E, ma, mode)
            r, to = L.swing_run(E, pred, 150, gate=g)
            r5 = L.line(f"MA{ma} {nm} slip5", r, E, f" 일회전 {to.mean():.1%} 시장밖 {(g != 1).mean():.0%}")
            r10 = L.line(f"MA{ma} {nm} slip10", L.swing_run(E, pred, 150, gate=g, slip=10)[0], E)
            print("   ", L.verdict(r5, r10))
            rows[f"MA{ma}{nm}"] = r
    yearly(E, rows)


def r05(E):
    """위험조정 라벨: h10 수익 / 과거 20일 변동성(t-1까지) -- 고변동 종목 쏠림과 MDD 겨냥"""
    vol = E["cc_df"].rolling(20).std().shift(1)
    lab = L.fwd_label(E["cc_df"], 10) / vol.clip(lower=0.005)
    pred = L.wf(E, lab, 12)
    rows = {}
    for ex in (100, 150):
        r, to = L.swing_run(E, pred, ex)
        r5 = L.line(f"위험조정 h10 exit{ex} slip5", r, E, f" 일회전 {to.mean():.1%}")
        r10 = L.line(f"위험조정 h10 exit{ex} slip10", L.swing_run(E, pred, ex, slip=10)[0], E)
        print("   ", L.verdict(r5, r10))
        rows[f"위험조정 x{ex}"] = r
    yearly(E, rows)


def r06(E):
    """매매일 제한(5일마다만 교체): 일별 예측 잡음에 따른 교체 감소. 후보 2개(r02 원라벨, r05 위험조정) x exit 150"""
    vol = E["cc_df"].rolling(20).std().shift(1)
    P = {"원라벨": L.wf(E, L.fwd_label(E["cc_df"], 10), 12),
         "위험조정": L.wf(E, L.fwd_label(E["cc_df"], 10) / vol.clip(lower=0.005), 12)}
    g = np.where(np.arange(len(E["cc"])) % 5 == 0, 1, 2)
    rows = {}
    for nm, pred in P.items():
        r, to = L.swing_run(E, pred, 150, gate=g)
        r5 = L.line(f"{nm} 5일마다 slip5", r, E, f" 일회전 {to.mean():.1%}")
        r10 = L.line(f"{nm} 5일마다 slip10", L.swing_run(E, pred, 150, gate=g, slip=10)[0], E)
        print("   ", L.verdict(r5, r10))
        rows[f"{nm} 5일"] = r
    yearly(E, rows)


def r07(E):
    """견고성 점검(최종 후보 선정용): 후보 2개 x (K 10/30, 모델 시드 1/2), exit 150, slip 5"""
    vol = E["cc_df"].rolling(20).std().shift(1)
    labs = {"원라벨": L.fwd_label(E["cc_df"], 10), "위험조정": L.fwd_label(E["cc_df"], 10) / vol.clip(lower=0.005)}
    for nm, lab in labs.items():
        base = L.wf(E, lab, 12)
        for k in (10, 30):
            L.line(f"{nm} K{k}", L.swing_run(E, base, 150, k=k)[0], E)
        for seed in (1, 2):
            pred = L.wf(E, lab, 12, params={"random_state": seed, "max_features": 0.7})
            L.line(f"{nm} 시드{seed}(특성 70% 샘플)", L.swing_run(E, pred, 150)[0], E)


def final(E):
    """홀드아웃 1회(2025-07-01~): 최종 후보 2개, h10 exit150 K20, 2025-07-01 이전 데이터로만 학습"""
    vol = E["cc_df"].rolling(20).std().shift(1)
    labs = {"원라벨": L.fwd_label(E["cc_df"], 10), "위험조정": L.fwd_label(E["cc_df"], 10) / vol.clip(lower=0.005)}
    rows = {}
    for nm, lab in labs.items():
        pred = L.wf(E, lab, 12)
        r, to = L.swing_run(E, pred, 150)
        r5 = L.line(f"{nm} slip5", r, E, f" 일회전 {to.mean():.1%}")
        r10 = L.line(f"{nm} slip10", L.swing_run(E, pred, 150, slip=10)[0], E)
        L.line(f"{nm} 비용0", L.swing_run(E, pred, 150, cost_mult=0)[0], E)
        print("   ", L.verdict(r5, r10))
        rows[nm] = r
    yearly(E, rows)
    m = pd.Series(rows["원라벨"], index=E["dates"][E["start"]:])
    k = pd.Series(E["kospi"], index=m.index)
    e = pd.Series(E["ew"], index=m.index)
    print(pd.DataFrame({"원라벨": (1 + m).resample("QE").prod() - 1, "위험조정": (1 + pd.Series(rows["위험조정"], index=m.index)).resample("QE").prod() - 1,
                        "동일비중": (1 + e).resample("QE").prod() - 1, "코스피": (1 + k).resample("QE").prod() - 1}).map(lambda v: f"{v:+.1%}").to_string())


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    name = sys.argv[1]
    E = L.setup(holdout=(name == "final"))
    L.header(E)
    globals()[name](E)
    print(f"이번 실행 시행(변형) 수: {L.TRIALS}")


if __name__ == "__main__":
    main()
