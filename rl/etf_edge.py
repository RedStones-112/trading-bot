"""지수 ETF 1분 매매(2026-11-28): (1) 거래세 없는 ETF (2) 선행지표 입력 (4) 지정가 체결.
KODEX200/코스닥150의 h분 뒤 수익률을 예측, 예상 > 왕복비용 x mult면 정방향, 반대로 크면 인버스. 당일 청산.
선행지표 유/무와 시장가/지정가를 나란히 비교. 데이터: rl/data/minute_etf, rl/data/minute, rl/data/leads.parquet
python -m rl.etf_edge"""
import sys
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from rl import intraday as I
from rl.minute_edge import positions, target

I.STEP, I.NB = 1, 381
K = I.NB - 1
PAIRS = [("069500", "114800"), ("229200", "251340")]
LEADERS = ["005930", "000660"]  # 지수를 끄는 대형주
FEE = I.FEE  # ETF: 거래세 없음


def load(path):
    I.MIN_DIR = path
    codes, days, bars, ok = I.load_bars()
    return {c: i for i, c in enumerate(codes)}, days, bars, ok


def past(c, o0, n):
    """[D,NB] 종가 -> n분 수익률(당일 안, 모자라면 시가 대비)"""
    base = np.concatenate([np.repeat(o0[:, None], n, 1), c[:, :-n]], axis=1)
    return c / base - 1


def own_features(b):
    o, h, l, c, v = (b[..., i] for i in range(5))
    o0 = o[:, 0]
    prevc = np.concatenate([[np.nan], c[:-1, -1]])
    pv, cv = np.cumsum(c * v, 1), np.cumsum(v, 1)
    vwap = np.where(cv > 0, pv / np.maximum(cv, 1), c)
    avg = pd.DataFrame(v).rolling(20, min_periods=3).mean().shift(1).values
    rep = lambda x: np.repeat(x[:, None], I.NB, 1)
    return [past(c, o0, n) for n in (1, 5, 15, 30, 60)] + [c / o0[:, None] - 1, c / vwap - 1,
            np.log((v + 1) / (avg + 1)), rep(o0 / prevc - 1), np.tile(np.arange(I.NB), (len(c), 1))]


def lead_features(days):
    """선행지표: 전일 15:30 이후 변화, 최근 1/3/24시간 변화. 그 시각에 이미 확정된 값만 사용."""
    L = pd.read_parquet("rl/data/leads.parquet")
    mins = np.r_[np.arange(540, 920), 930]
    t = (pd.DatetimeIndex(days).values[:, None] + mins.astype("timedelta64[m]")).ravel()
    prev = pd.DatetimeIndex(days).to_series().shift(1).values
    prev_t = np.repeat(prev + np.timedelta64(930, "m"), I.NB)
    out = []
    for name in L.columns:
        s = L[name].dropna()
        def at(x):
            i = s.index.values.searchsorted(x, side="right") - 1
            return np.where((i >= 0) & ~np.isnat(x), s.values[np.maximum(i, 0)], np.nan)
        now = at(t)
        for ref in [at(prev_t)] + [at(t - np.timedelta64(n, "h")) for n in (1, 3, 24)]:
            out.append((now / ref - 1).reshape(len(days), I.NB))
    return out


def trade(pos, b, slip, limit):
    """pos[K] 목표 보유(봉 k 마감 판단). -> (당일 수익률, 매수 횟수)
    시장가: 1분 뒤 종가 체결, 편도 수수료+호가 반틱. 지정가: 봉 k 종가에 주문, 다음 봉이 그 값을 '뚫어야' 체결(수수료만),
    미체결이면 다음 분에 새 가격으로 재주문. 장마감 잔량은 시장가."""
    h, l, c = b[:, 1], b[:, 2], b[:, 3]
    v, held, n = 1.0, False, 0
    for k in range(K):
        want = bool(pos[k])
        if held: v *= c[k + 1] / c[k]
        if want and not held:
            if not limit: v *= 1 - FEE - slip; held, n = True, n + 1
            elif k + 1 < K and l[k + 1] < c[k]: v *= c[k + 1] / c[k] * (1 - FEE); held, n = True, n + 1
        elif held and not want:
            if not limit: v *= 1 - FEE - slip; held = False
            elif k + 1 < K and h[k + 1] > c[k]: v *= c[k] / c[k + 1] * (1 - FEE); held = False
    if held: v *= 1 - FEE - slip
    return v - 1, n


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ei, days, eb, eok = load("rl/data/minute_etf")
    si, sdays, sb, _ = load("rl/data/minute")
    sday = {d: i for i, d in enumerate(sdays)}
    assert all(d in sday for d in days), "대형주 데이터에 없는 날짜"
    lead_s = []
    for code in LEADERS:
        b = sb[si[code]][[sday[d] for d in days]]
        o0, c = b[:, 0, 0], b[..., 3]
        lead_s += [past(c, o0, 5), past(c, o0, 30), c / o0[:, None] - 1]
    ext = lead_features(days) + lead_s
    ok = np.all([eok[ei[x]] for p in PAIRS for x in p], axis=0)
    use = np.where(ok)[0]
    cut = use[int(len(use) * 0.8)]
    tr, te = use[use < cut], use[use >= cut]
    feats, y_src, slip = {}, {}, {}
    for j, (up, dn) in enumerate(PAIRS):
        base = own_features(eb[ei[up]]) + [np.full((len(days), I.NB), j)]
        feats[up] = {name: np.nan_to_num(np.stack(base + extra, -1)[:, :K]).astype(np.float32)
                     for name, extra in (("선행지표 없음", []), ("선행지표 있음", ext))}
        c, o = eb[ei[up]][..., 3], eb[ei[up]][..., 0]
        y_src[up] = np.nan_to_num(c / np.concatenate([o[:, :1], c[:, :-1]], 1) - 1)[None]
        for code in (up, dn):
            slip[code] = 2.5 / np.nanmedian(eb[ei[code]][..., 3])  # ETF 호가 5원의 반틱
    # 2000원 미만 ETF는 호가 1원
    for code in slip:
        px = np.nanmedian(eb[ei[code]][..., 3])
        if px < 2000: slip[code] = 0.5 / px
    print(f"학습 {str(days[tr[0]])[:10]}~{str(days[tr[-1]])[:10]} {len(tr)}일 / 테스트 ~{str(days[te[-1]])[:10]} {len(te)}일")
    print("편도 슬리피지(bp): " + ", ".join(f"{c} {s * 1e4:.1f}" for c, s in slip.items()) + f" / 수수료 {FEE * 1e4:.1f}bp")
    hold = lambda code, ds: np.prod([eb[ei[code]][d, -1, 3] / eb[ei[code]][d, 0, 0] for d in ds]) - 1
    print("시가매수-종가매도(테스트): " + ", ".join(f"{c} {hold(c, te):+.1%}" for p in PAIRS for c in p))
    for h in (10, 30, 60, 380):
        y = {up: target(y_src[up], h)[0] for up, _ in PAIRS}
        for name in ("선행지표 없음", "선행지표 있음"):
            X = np.concatenate([feats[up][name][tr, ::3].reshape(-1, feats[up][name].shape[-1]) for up, _ in PAIRS])
            Y = np.concatenate([y[up][tr, ::3].ravel() for up, _ in PAIRS])
            m = HistGradientBoostingRegressor(max_iter=200, learning_rate=0.05, max_leaf_nodes=31, min_samples_leaf=500,
                                              l2_regularization=1.0, random_state=0, early_stopping=False).fit(X, Y)
            pred = {up: m.predict(feats[up][name].reshape(-1, X.shape[1])).reshape(len(days), K) for up, _ in PAIRS}
            corr = lambda ds: np.corrcoef(np.concatenate([pred[u][ds].ravel() for u, _ in PAIRS]),
                                          np.concatenate([y[u][ds].ravel() for u, _ in PAIRS]))[0, 1]
            print(f"\nh={h:<3} {name}: 예측-실제 상관 학습 {corr(tr):+.3f} / 테스트 {corr(te):+.3f}", flush=True)
            for limit in (False, True):
                for mult in (1, 2):
                    res = []
                    for ds in (te, tr):
                        daily, n = np.zeros((len(PAIRS), len(ds))), 0
                        for j, (up, dn) in enumerate(PAIRS):
                            for code, sign in ((up, 1), (dn, -1)):
                                cost = 2 * (FEE + slip[code])  # 문턱은 두 체결방식에 동일(공정 비교)
                                pos = positions(sign * pred[up][ds], cost * mult)
                                for i, d in enumerate(ds):
                                    r, k = trade(pos[i], eb[ei[code]][d], slip[code], limit)
                                    daily[j, i] = (1 + daily[j, i]) * (1 + r) - 1; n += k
                        res.append((np.prod(1 + daily.mean(0)) - 1, n / len(ds) / len(PAIRS)))
                    print(f"   {'지정가' if limit else '시장가'} 비용x{mult}: 테스트 {res[0][0]:+7.2%} (매수 {res[0][1]:.1f}회/일)"
                          f" | 학습 {res[1][0]:+8.2%}")


if __name__ == "__main__":
    main()
