"""1분봉 방향 예측 매매(2026-11-28): 종목별로 매 분 오름 예측 -> 매수(보유면 유지), 내림 -> 매도(없으면 유지).
같은 종목 인버스(삼성전자/하이닉스)는 반대로. 당일 청산. 모델은 intraday_dir(h=1)를 1분봉으로 학습(전 종목 공유).
python -m rl.minute_dir train --seed 0 | eval [--on train] [--delay 1]  (delay = 예측 후 몇 분 뒤 체결)"""
import argparse, os, sys
import numpy as np
from rl import intraday as I
from rl import intraday_dir as D
from rl import intraday_inv as V

I.STEP, I.NB, I.W = 1, 381, 30  # 09:00~15:19(380) + 15:30 단일가, 관측 창 30분
D.path = lambda h, seed: f"rl/models/min1_s{seed}.zip"
INV = {c: V.MATCH[c] for c in ("005930", "000660")}  # 같은 종목 인버스가 있는 것만


def sim(pos, r, buy, sell):
    """pos[D,K] 0/1, r[D,K] 해당 구간 수익률 -> 일별 수익률, 일평균 매수 횟수. 마지막엔 전량 청산."""
    d = np.diff(np.pad(pos.astype(np.int8), ((0, 0), (1, 1))), axis=1)
    n_in, n_out = (d > 0).sum(1), (d < 0).sum(1)
    return np.prod(1 + pos * r, axis=1) * (1 - buy) ** n_in * (1 - sell) ** n_out - 1, n_in.mean()


def evaluate(a):
    from stable_baselines3 import PPO
    codes, days, f, r, tr, te = D.data()
    pairs = te if a.on == "test" else tr
    tdays = sorted({d for _, d in pairs})
    ir, has, islip = {}, {}, {}
    I.MIN_DIR, old = V.INV_DIR, I.MIN_DIR
    icodes, idays, ib, _ = I.load_bars()
    I.MIN_DIR = old
    di = {d: i for i, d in enumerate(idays)}
    for c, e in INV.items():
        j = icodes.index(e)
        b = np.stack([ib[j, di[d]] if d in di else np.full(ib.shape[2:], np.nan) for d in days])
        o, cl = b[..., 0], b[..., 3]
        ir[c] = np.nan_to_num(cl / np.concatenate([o[:, :1], cl[:, :-1]], axis=1) - 1)
        has[c] = ~np.isnan(cl[:, 0])
        islip[c] = max(0.0002, (1 if np.nanmedian(cl) < 2000 else 5) / np.nanmedian(cl) / 2)
    print(f"{a.on} {str(days[tdays[0]])[:10]}~{str(days[tdays[-1]])[:10]} {len(tdays)}일, 체결 지연 {a.delay}분")
    for seed in (0, 1, 2):
        if not os.path.exists(D.path(1, seed)): continue
        m = PPO.load(D.path(1, seed), device="cpu")
        print(f"\n[s{seed}] 종목      적중률  매수/일 | 누적(비용포함) 누적(비용0) 보유만 | 인버스: 매수/일 비용포함  비용0  보유만")
        total = []
        for s, c in enumerate(codes):
            ds = [d for x, d in pairs if x == s]
            up = np.stack([D.p_up(m, np.stack([D.obs_at(f, s, d, k, 1.0) for k in range(I.NB - 1)])) > 0.5 for d in ds])
            nxt = r[s][ds][:, 1:]
            hit = np.mean(up[nxt != 0] == (nxt[nxt != 0] > 0))
            # k분 마감 예측을 delay분 뒤 체결: 앞 delay개 구간은 무포지션
            held = lambda p: np.pad(p, ((0, 0), (a.delay, 0)))[:, :I.NB - 1]
            net, n = sim(held(up), nxt, I.FEE + 0.0002, I.FEE + 0.0002 + I.TAX)
            gross, _ = sim(held(up), nxt, 0, 0)
            cum = lambda x: np.prod(1 + x) - 1
            line = f"      {c}  {hit:6.2%}  {n:6.1f} | {cum(net):>10.2%} {cum(gross):>12.2%} {cum(np.prod(1 + nxt, axis=1) - 1):>8.2%}"
            total.append(cum(net))
            if c in INV:
                mask = has[c][ds][:, None]
                inxt = ir[c][ds][:, 1:]
                pos = held(~up) & mask
                inet, n = sim(pos, inxt, I.FEE + islip[c], I.FEE + islip[c])  # ETF: 거래세 없음
                igross, _ = sim(pos, inxt, 0, 0)
                hold = np.where(mask[:, 0], np.prod(1 + inxt, axis=1) - 1, 0)
                line += f" | {n:6.1f} {cum(inet):>8.2%} {cum(igross):>8.2%} {cum(hold):>8.2%}"
            print(line, flush=True)
        print(f"      종목 매매 누적 평균(비용포함) {np.mean(total):.2%}")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["train", "eval"])
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--timesteps", type=int, default=2000000)
    ap.add_argument("--on", choices=["test", "train"], default="test")
    ap.add_argument("--delay", type=int, default=0)
    a = ap.parse_args()
    a.h = 1
    D.train(a) if a.cmd == "train" else evaluate(a)


if __name__ == "__main__":
    main()
