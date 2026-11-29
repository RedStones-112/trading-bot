"""루프 2 회전. python -m rl.loop2_rounds r00 | tee rl/models/loop2_r00.txt"""
import os, sys
import numpy as np
import pandas as pd
from rl import loop as L
from rl import loop2 as M


def lab_raw(E, h=10):
    return L.fwd_label(E["cc_df"], h)


def lab_ra(E, h=10):
    vol = E["cc_df"].rolling(20).std().shift(1)
    return L.fwd_label(E["cc_df"], h) / vol.clip(lower=0.005)


def r00(E):
    """출발점: r02(원라벨 h10 exit150 K20) -> 최고로 등록, r05(위험조정)는 비교 기록"""
    if os.path.exists(M.BEST):
        os.remove(M.BEST)
    m = M.evaluate(E, "r02 원라벨 h10 x150", lab_raw(E), 12)
    M.judge("r02 원라벨 h10 x150", m, "label=raw h10, exit150, K20, alpha0")
    m = M.evaluate(E, "r05 위험조정 h10 x150", lab_ra(E), 12)
    M.judge("r05 위험조정 h10 x150", m, "label=risk-adj h10, exit150, K20, alpha0")


def preds(E, label, gap=12, X=None, params=None):
    out = {}
    for sd in M.SEEDS:
        p = {"random_state": sd, "max_features": 0.7}
        p.update(params or {})
        out[sd] = L.wf(E, label, gap, X=X, params=p)
    return out.__getitem__


def r01(E):
    """시총비중 보유: 신규 매수 자금을 시총^alpha(0.5/1.0)로 배분 -- 대형주 장세 추종(위험조정 라벨)"""
    P = preds(E, lab_ra(E))
    for a in (0.5, 1.0):
        nm = f"위험조정 x150 시총^{a}"
        M.judge(nm, M.evaluate(E, nm, P, 12, {"alpha": a}), f"label=risk-adj h10, exit150, K20, alpha{a}")


def lab_resid(E, h=10, risk=True):
    """코스피 대비 초과수익 라벨: 미래 h일 수익 - beta*지수 h일 수익(beta는 과거 120일), 위험조정은 잔차 변동성으로 나눔."""
    cc = E["cc_df"]
    k = pd.read_parquet("rl/data/kr_market.parquet").spy.reindex(cc.index).ffill().pct_change()
    cov = cc.rolling(120, min_periods=60).cov(k)
    beta = cov.div(k.rolling(120, min_periods=60).var(), axis=0).shift(1).clip(-1, 3).fillna(1)
    kf = L.fwd_label(pd.DataFrame({"k": k}), h)["k"]
    res = L.fwd_label(cc, h) - beta.mul(kf, axis=0)
    if risk:
        rv = (cc - beta.mul(k, axis=0)).rolling(20).std().shift(1)
        res = res / rv.clip(lower=0.005)
    return res


def r02(E):
    """코스피 대비 초과수익(베타 잔차) 라벨 -- 시장 방향 잡음 제거, 위험조정/원값 2종"""
    for risk in (True, False):
        nm = f"베타잔차{'/잔차변동성' if risk else ''} h10 x150"
        M.judge(nm, M.evaluate(E, nm, preds(E, lab_resid(E, risk=risk)), 12), f"label=beta-resid risk={risk} h10, exit150, K20")


def r03(E):
    """시드 편차(35~95%) 원인 = 모델 분산 -> 강한 규제(잎 최소 2000, l2 1, 얕은 학습률 + 트리 수 증가)"""
    pr = {"max_iter": 300, "learning_rate": 0.03, "min_samples_leaf": 2000, "l2_regularization": 1.0}
    nm = "위험조정 h10 x150 강규제"
    M.judge(nm, M.evaluate(E, nm, preds(E, lab_ra(E), params=pr), 12), f"label=risk-adj h10, exit150, K20, gbm {pr}")


def final(E):
    """참고용(재사용된 홀드아웃, 신뢰도 낮음): 최종 최고 모델 1개"""
    m = M.evaluate(E, "최종 최고: 위험조정 h10 x150", lab_ra(E), 12)
    r = L.stats(E["ew"], E)
    print(f"   동일비중 {r['ew']:+.1%}, 코스피 {r['kospi']:+.1%}(지수 파일 11-24까지)")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    E = L.setup(holdout=(sys.argv[1] == "final"))
    L.header(E)
    globals()[sys.argv[1]](E)
    print(f"이번 실행 시행 수(시드 포함): {M.TRIALS[0]}")


if __name__ == "__main__":
    main()
