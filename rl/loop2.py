"""단기전략 개선 루프 2(이전 최고 대비, 2026-11-29 백그라운드). python -m rl.loop2 <round>
선택 구간 2018-01~2025-06 walk-forward만 사용. 모델 시드 3개(GBM 특성 70% 샘플, random_state 0/1/2) 평균으로 비교.
개선 판정(고정): 5bp 누적 > 최고, 10bp 누적 >= 최고, MDD 악화 <= 5%p."""
import json, os, sys
import numpy as np
import pandas as pd
from rl import loop as L
from rl import swing as S

SEEDS = (0, 1, 2)
BEST = "rl/models/loop2_best.json"
TRIALS = [0]


def sim(E, pred, exit_rank=150, k=20, alpha=0.0, slip=5, gate=None, min_hold=0, cost_mult=1.0):
    """t-1 예측으로 t 종가 매매. alpha: 신규 매수 자금을 (시총^alpha)로 배분(0=동일, 1=시총비중).
    min_hold: 매수 후 이 거래일 수 전에는 순위로 매도하지 않음."""
    L.cost(slip)
    cc, tradable, start = E["cc"], E["tradable"], E["start"]
    cap = np.nan_to_num(E["d"]["cap"].values.astype("float64"))
    n = cc.shape[1]
    w, cash, age = np.zeros(n), 1.0, np.zeros(n, int)
    rets, turn = [], []
    for t in range(start, len(cc)):
        before = w.sum() + cash
        w = w * (1 + cc[t])
        age += 1
        p = np.where(np.isnan(pred[t - 1]), -np.inf, pred[t - 1])
        order = np.argsort(-p, kind="stable")
        rank = np.empty(n, int)
        rank[order] = np.arange(n)
        g = 1 if gate is None else gate[t]
        sell = (w > 0) & ((rank >= exit_rank) & (age >= min_hold) | ~np.isfinite(p)) & tradable[t]
        if g == -1:
            sell = (w > 0) & tradable[t]
        sold = w[sell].sum()
        cash += sold * (1 - S.SELL * cost_mult)
        w[sell] = 0
        bought = 0.0
        slots = k - int((w > 0).sum())
        if g == 1 and slots > 0 and cash > 1e-9:
            cand = [i for i in order[:exit_rank] if w[i] == 0 and np.isfinite(p[i]) and tradable[t, i] and cc[t, i] < 0.29][:slots]
            if cand:
                cand = np.array(cand)
                held = w > 0
                if alpha > 0:
                    # 목표: 보유+신규 전체를 cap^alpha 비중으로 볼 때 신규 종목 몫만큼 현금 배분(현금 한도 내)
                    sc = cap[t - 1] ** alpha
                    tot_sc = sc[held].sum() + sc[cand].sum() + sc[cand].mean() * (slots - len(cand))
                    want = (w.sum() + cash) * sc[cand] / tot_sc
                    spend = min(cash * len(cand) / slots, want.sum()) if want.sum() > 0 else 0
                    alloc = want / want.sum() * spend if want.sum() > 0 else np.zeros(len(cand))
                else:
                    alloc = np.full(len(cand), cash / slots)
                w[cand] = alloc * (1 - S.BUY * cost_mult)
                age[cand] = 0
                bought = alloc.sum()
                cash -= bought
        after = w.sum() + cash
        rets.append(after / before - 1)
        turn.append((sold + bought) / 2 / after)
    L.cost(5)
    return np.array(rets), np.array(turn)


def evaluate(E, name, label, gap, sim_kw=None, X=None, extra_params=None):
    """시드 3개 평균 지표. -> dict(cum, cum10, mdd, ann, yr_win, turn)"""
    sim_kw = sim_kw or {}
    rows = []
    for sd in SEEDS:
        p = {"random_state": sd, "max_features": 0.7}
        p.update(extra_params or {})
        pred = L.wf(E, label, gap, X=X, params=p) if not callable(label) else label(sd)
        r5, to = sim(E, pred, **sim_kw)
        r10, _ = sim(E, pred, slip=10, **sim_kw)
        a, b = L.stats(r5, E), L.stats(r10, E)
        rows.append(dict(cum=a["cum"], cum10=b["cum"], mdd=a["mdd"], ann=a["ann"], yr_win=a["yr_win"], turn=to.mean()))
        TRIALS[0] += 1
    m = {k: float(np.mean([r[k] for r in rows])) for k in rows[0]}
    m["seeds"] = [round(r["cum"], 4) for r in rows]
    print(f"{name:<36} 누적 {m['cum']:+7.1%} 10bp {m['cum10']:+7.1%} MDD {m['mdd']:6.1%} 연 {m['ann']:+5.1%} "
          f"이긴해 {m['yr_win']:.1f}/8 일회전 {m['turn']:.1%} 시드별 {' '.join(f'{x:+.0%}' for x in m['seeds'])}", flush=True)
    return m


def judge(name, m, spec):
    """현재 최고와 비교, 개선이면 갱신. spec: 재현용 설정 설명."""
    best = json.load(open(BEST, encoding="utf-8")) if os.path.exists(BEST) else None
    if best is None:
        ok = True
    else:
        b = best["m"]
        ok = m["cum"] > b["cum"] and m["cum10"] >= b["cum10"] and m["mdd"] >= b["mdd"] - 0.05
        print(f"   vs 최고[{best['name']}] 누적 {m['cum'] - b['cum']:+.1%}p, 10bp {m['cum10'] - b['cum10']:+.1%}p, "
              f"MDD {m['mdd'] - b['mdd']:+.1%}p -> {'채택(새 최고)' if ok else '기각'}")
    if ok:
        json.dump({"name": name, "m": m, "spec": spec}, open(BEST, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return ok
