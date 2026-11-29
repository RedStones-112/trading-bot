"""예상 상승폭이 거래비용을 넘을 때만 매매(2026-11-28). 1분봉, h분 뒤 수익률을 회귀 예측(HistGradientBoosting).
진입: 예상 > 왕복비용 x mult / 청산: 예상 < 0 또는 장마감. 인버스(-2배, 삼성전자/하이닉스)는 -2 x 예상으로 같은 규칙.
판단은 매 분, 체결은 1분 뒤. python -m rl.minute_edge --h 10,30,60,380 --mult 1,2"""
import argparse, sys
import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from rl import intraday as I
from rl import intraday_dir as D
from rl import minute_dir as M  # 1분봉 설정(I.STEP/NB/W) 적용

SLIP = 0.0002


def target(r, h):
    """봉 k에서 판단 -> k+1 종가 체결 후 h분(당일 안) 수익률. [S,D,NB-1]"""
    c = np.cumprod(1 + r, axis=2)
    start = np.arange(I.NB - 1) + 1
    return c[..., np.minimum(start + h, I.NB - 1)] / c[..., start] - 1


def positions(pred, enter):
    """pred[D,K] -> 보유 0/1: 예상 > enter면 매수, 예상 < 0이면 매도, 그 사이는 유지. 하루마다 무포지션 시작."""
    pos = np.zeros(pred.shape, bool)
    cur = np.zeros(len(pred), bool)
    for k in range(pred.shape[1]):
        cur = np.where(cur, pred[:, k] >= 0, pred[:, k] > enter)
        pos[:, k] = cur
    return pos


def inverse_data(days):
    out = {}
    I.MIN_DIR, old = M.V.INV_DIR, I.MIN_DIR
    codes, idays, bars, _ = I.load_bars()
    I.MIN_DIR = old
    di = {d: i for i, d in enumerate(idays)}
    for c, e in M.INV.items():
        j = codes.index(e)
        b = np.stack([bars[j, di[d]] if d in di else np.full(bars.shape[2:], np.nan) for d in days])
        o, cl = b[..., 0], b[..., 3]
        r = np.nan_to_num(cl / np.concatenate([o[:, :1], cl[:, :-1]], axis=1) - 1)
        px = np.nanmedian(cl)
        out[c] = r, ~np.isnan(cl[:, 0]), max(SLIP, (1 if px < 2000 else 5) / px / 2)
    return out


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--h", default="10,30,60,380")
    ap.add_argument("--mult", default="1,2")
    a = ap.parse_args()
    codes, days, f, r, tr, te = D.data()
    inv = inverse_data(days)
    K = I.NB - 1
    X = lambda s, d, step: np.stack([D.obs_at(f, s, d, k, 1.0)[:-1] for k in range(0, K, step)])
    Xtr = np.concatenate([X(s, d, 3) for s, d in tr])  # 메모리 절약: 학습은 3분 간격 표본
    hs = [int(x) for x in a.h.split(",")]
    models = {}
    for h in hs:
        y = target(r, h)
        ytr = np.concatenate([y[s, d, ::3] for s, d in tr])
        models[h] = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.05, max_leaf_nodes=31,
                                                  min_samples_leaf=500, l2_regularization=1.0, random_state=0,
                                                  early_stopping=False).fit(Xtr, ytr)
        print("fit h", h, flush=True)
    del Xtr
    preds = {h: np.zeros((len(codes), len(days), K)) for h in hs}
    for s in range(len(codes)):
        for d in sorted({d for _, d in tr + te}):
            x = X(s, d, 1)
            for h in hs: preds[h][s, d] = models[h].predict(x)

    stock_cost = I.FEE + SLIP, I.FEE + SLIP + I.TAX
    held = lambda p: np.pad(p, ((0, 0), (1, 0)))[:, :K]  # 1분 뒤 체결
    for name, pairs in (("테스트", te), ("학습", tr)):
        tdays = sorted({d for _, d in pairs})
        print(f"\n=== {name} {str(days[tdays[0]])[:10]}~{str(days[tdays[-1]])[:10]} {len(tdays)}일")
        for h in hs:
            y = target(r, h)
            p = np.concatenate([preds[h][s, d] for s, d in pairs]); t = np.concatenate([y[s, d] for s, d in pairs])
            print(f"\n-- h={h}분  예측-실제 상관 {np.corrcoef(p, t)[0, 1]:+.3f}  예상>비용 비율 {np.mean(p > sum(stock_cost)):.2%}"
                  f" (그때 실제 평균 {np.mean(t[p > sum(stock_cost)]) if np.any(p > sum(stock_cost)) else 0:+.3%})")
            for mult in [float(x) for x in a.mult.split(",")]:
                daily, n_all, rows = np.zeros((len(codes), len(tdays))), [], []
                for s, c in enumerate(codes):
                    ds = [d for x, d in pairs if x == s]
                    idx = [tdays.index(d) for d in ds]
                    pos = held(positions(preds[h][s][ds], sum(stock_cost) * mult))
                    net, n = M.sim(pos, r[s][ds][:, 1:], *stock_cost)
                    daily[s, idx] = net; n_all.append(n)
                    row = f"{c} {np.prod(1 + net) - 1:+7.1%}({n * len(ds):.0f}회)"
                    if c in inv:
                        ir, has, islip = inv[c]
                        cost = I.FEE + islip
                        pos = held(positions(-2 * preds[h][s][ds], 2 * cost * mult)) & has[ds][:, None]
                        inet, m = M.sim(pos, ir[ds][:, 1:], cost, cost)
                        row += f" 인버스 {np.prod(1 + inet) - 1:+.1%}({m * len(ds):.0f}회)"
                    rows.append(row)
                print(f"   비용x{mult:g}: 종목 10개 균등 {np.prod(1 + daily.mean(0)) - 1:+.2%}, 종목당 매수 {np.mean(n_all):.2f}회/일")
                print("     " + " | ".join(rows))


if __name__ == "__main__":
    main()
