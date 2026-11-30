"""정수 주식 배분 규칙 비교(2026-11-30). python -m rl.whole_share [계좌원=9950000]
1천만원을 99종목에 나누면 종목당 ~10만원이라 주가가 그보다 비싼 종목은 내림(floor)으로 0주 -> 현금 60%대가 남는 문제.
모델 목표비중은 그대로 두고 '비중 -> 주식 수' 변환만 바꿔 비교. 목표비중은 모든 규칙이 같은 것(소수 주식 이상 포트폴리오 경로로 계산).
선택 기준(결과를 보기 전에 고정): 두 테스트 구간 모두 이상 포트폴리오 대비 추적오차(연율)가 현행보다 작은 규칙 중 두 구간 합이 최소.
수익률은 참고(수익률로 고르지 않음). 월 1회(21거래일), 비용 11bp, 매매 생략 규칙은 봇과 동일(3만원/25%). 구간별로 학습에 쓰지 않은 모델.
한계: 수정주가라 과거에는 실제보다 싼 가격으로 나온 종목이 있음(액면분할) -> 살 수 있는 종목 수가 실제보다 많게 나올 수 있음."""
import sys
import numpy as np
import pandas as pd
from stable_baselines3 import PPO
from rl.features import load

DATA, MARKET = "rl/data/kr_cap100.parquet", "rl/data/kr_market.parquet"
WINDOW, K, COST, RESERVE, MIN_KRW, MIN_FRAC = 10, 21, 0.0011, 0.02, 30000, 0.25


def whole(w, price, inv, cap=1.0, rescale=False, topk=0):
    """w 목표비중[N], price[N] -> 주식 수[N]. 봇(src/rl_alloc.hpp)과 같은 규칙.
    1) 내림 2) 1주 더 담아도 목표금액의 cap배 이하인 종목을 부족액 큰 순으로 1주씩
    3) rescale: 남은 돈을 이미 담긴 종목에 (목표비중 대비 가장 덜 담긴 순으로) 1주씩."""
    w = np.where(np.isfinite(price) & (price > 0), w, 0.0).copy()
    if topk:
        w[np.argsort(-w, kind="stable")[topk:]] = 0.0
        w *= 1 / max(w.sum(), 1e-9)
    p = np.where(w > 0, price, np.inf)
    goal = w * inv
    q = np.floor(goal / p)
    left = inv - (q * np.where(w > 0, price, 0)).sum()
    if cap > 1:
        val = q * np.where(w > 0, price, 0)
        ok = (w > 0) & (val + p <= cap * goal)
        for i in np.argsort(-(goal - val), kind="stable"):
            if ok[i] and p[i] <= left:
                q[i] += 1; left -= p[i]
    if rescale:
        while True:
            c = np.where((q > 0) & (p <= left), q * np.where(w > 0, price, 0) / np.maximum(goal, 1e-9), np.inf)
            i = int(np.argmin(c + np.where(np.isfinite(c), p / np.maximum(goal, 1e-9) , 0)))
            if not np.isfinite(c[i]):
                break
            q[i] += 1; left -= p[i]
    return q


RULES = {"현행(내림)": {}, "반올림(1.5배)": dict(cap=1.5), "2배까지": dict(cap=2), "재배분만": dict(rescale=True),
         "1.5배+재배분": dict(cap=1.5, rescale=True), "2배+재배분": dict(cap=2, rescale=True),
         "3배+재배분": dict(cap=3, rescale=True), "5배+재배분": dict(cap=5, rescale=True),
         "상위50+2배+재배분": dict(cap=2, rescale=True, topk=50), "상위30+2배+재배분": dict(cap=2, rescale=True, topk=30)}


def stats(v, ideal):
    r, ri = v[1:] / v[:-1] - 1, ideal[1:] / ideal[:-1] - 1
    return v[-1] - 1, (v / np.maximum.accumulate(v) - 1).min(), (r - ri).std() * np.sqrt(252)


def period(name, start, end, models, acct, px):
    d = load(DATA, ext=True, market=MARKET).split(start, end)
    price = px.reindex(index=pd.DatetimeIndex(d.dates), columns=d.tickers).ffill().values
    T, N = len(d.dates), len(d.tickers)
    ms = [PPO.load(m, device="cpu") for m in models]
    ts = list(range(WINDOW, T - 1, K))
    # 이상(소수 주식) 경로 + 목표비중
    w = np.zeros(N + 1); w[-1] = 1
    tgt, v, ideal = {}, 1.0, [1.0]
    for t in range(WINDOW, T - 1):
        if t in set(ts):
            f = d.feats[t - WINDOW + 1:t + 1]
            obs = np.concatenate([f.ravel(), w, d.elig[t]]).astype(np.float32)
            a = np.zeros(N + 1); a[-1] = -2
            a += 0.3 * np.mean([m.predict(obs, deterministic=True)[0] for m in ms], axis=0)
            a[:-1][~d.elig[t] | ~np.isfinite(price[t])] = -1e9
            e = np.exp(a - a.max()); nw = e / e.sum()
            tgt[t] = nw[:-1].copy()
            v *= 1 - COST * np.abs(nw[:-1] - w[:-1]).sum(); w = nw
        r = d.rets[t + 1]
        g = 1 + w[:-1] @ r
        w = np.append(w[:-1] * (1 + r), w[-1]) / g; v *= g; ideal.append(v)
    ideal = np.array(ideal)
    print(f"\n[{name}] {str(d.dates[WINDOW])[:10]}~{str(d.dates[-1])[:10]}, 계좌 {acct:,.0f}원, 이상 포트폴리오 {ideal[-1] - 1:+.1%}", flush=True)
    print(f"{'규칙':<16}{'누적':>9}{'MDD':>9}{'추적오차':>9}{'투자비중':>9}{'보유종목':>8}{'월회전':>8}{'최대1종목':>9}")
    out = {}
    for rn, kw in RULES.items():
        # 수익률은 학습과 같은 rets로 굴림(가격 결측/상폐 처리 동일): 보유금액 val을 들고 감
        val, cash, vals, inv_s, n_s, to_s, mx = np.zeros(N), acct, [1.0], [], [], [], []
        for t in range(WINDOW, T - 1):
            if t in tgt:
                p = price[t]; eq = val.sum() + cash
                cur = np.where(np.isfinite(p) & (p > 0), val / np.where(p > 0, p, 1), 0)  # 주식 수(배당/보정으로 소수일 수 있음)
                q = whole(tgt[t], p, eq * (1 - RESERVE), **kw)
                dv = np.abs(q - cur) * np.nan_to_num(p)
                skip = (q > 0) & ((dv < MIN_KRW) | (dv < MIN_FRAC * np.maximum(q, cur) * np.nan_to_num(p)))
                dq = np.where(skip, 0, q - cur)
                buys, sells = np.maximum(dq, 0) * np.nan_to_num(p), np.maximum(-dq, 0) * np.nan_to_num(p)
                avail = cash + sells.sum()
                for i in np.argsort(-buys):  # 큰 매수부터, 현금 안에서 정수주
                    if buys[i] <= 0: break
                    if buys[i] > avail:
                        buys[i] = np.floor(avail / p[i]) * p[i]
                    avail -= buys[i]
                val = val + buys - sells
                traded = buys.sum() + sells.sum()
                cash = avail - COST * traded
                inv_s.append(val.sum() / (val.sum() + cash)); n_s.append((val > 1).sum()); to_s.append(traded / eq)
                mx.append(val.max() / (val.sum() + cash))
            val = val * (1 + d.rets[t + 1]); vals.append((val.sum() + cash) / acct)
        c, m, te = stats(np.array(vals), ideal)
        out[rn] = te
        print(f"{rn:<16}{c:>+9.1%}{m:>9.1%}{te:>9.2%}{np.mean(inv_s):>9.1%}{np.mean(n_s):>8.0f}{np.mean(to_s):>8.1%}{max(mx):>9.1%}", flush=True)
    return out


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    acct = float(sys.argv[1]) if len(sys.argv) > 1 else 9950000.0
    px = pd.read_parquet(DATA).pivot(index="date", columns="ticker", values="close").sort_index()
    a = period("2021~ (2015~2020 학습)", "2021-01-01", None, [f"rl/models/kc_r_s{i}.zip" for i in range(3)], acct, px)
    b = period("2015-12~2020 (2021~ 학습)", "2015-11-30", "2021-01-01", [f"rl/models/kc_f_s{i}.zip" for i in range(3)], acct, px)
    base = "현행(내림)"
    good = {r: a[r] + b[r] for r in a if r != base and a[r] < a[base] and b[r] < b[base]}
    print("\n선택(추적오차 합 최소):", min(good, key=good.get) if good else "없음(현행 유지)")


if __name__ == "__main__":
    main()
