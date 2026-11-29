"""종목별 단일종목 강화학습(2026-11-25 실험). 종목마다 독립 PPO 에이전트가 그 종목 보유비중(0/50/100%)만 결정.
관측: 최근 10일 x 19특성(종목 13 + 시장 6, features.load(ext=True)) + 현재 보유비중.
보상: log(1 + pos*r_{t+1} - cost*|dpos|). 비교: 같은 종목 매수 후 보유.
학습: python -m rl.single train --ticker 005930 --seed 0
평가: python -m rl.single eval --tickers 005930,000660 --seeds 0,1,2"""
import argparse, os, sys
import numpy as np
import gymnasium as gym
from gymnasium import spaces
from rl.features import load

DATA, MARKET = "rl/data/kr_cap300.parquet", "rl/data/kr_market.parquet"
TRAIN = ("2015-11-25", "2023-11-25")
TEST = ("2023-11-25", "2025-11-25")
POS = np.array([0.0, 0.5, 1.0])
W = 10


class SingleStockEnv(gym.Env):
    def __init__(self, feats, rets, cost_bps=11.0, episode_len=None, random_start=False):
        self.f, self.r, self.cost = feats, rets, cost_bps / 1e4
        self.T, self.F = feats.shape
        self.episode_len, self.random_start = episode_len, random_start
        self.action_space = spaces.Discrete(len(POS))
        self.observation_space = spaces.Box(-np.inf, np.inf, (W * self.F + 1,), np.float32)

    def _obs(self):
        return np.append(self.f[self.t - W + 1:self.t + 1].ravel(), self.pos).astype(np.float32)

    def reset(self, seed=None, options=None):
        super().reset(seed=seed)
        lo, hi = W, self.T - 2
        if self.episode_len:
            hi = max(lo, self.T - 1 - self.episode_len)
        self.t = int(self.np_random.integers(lo, hi + 1)) if self.random_start else lo
        self.end = min(self.T - 2, self.t + self.episode_len) if self.episode_len else self.T - 2
        self.pos, self.value = 0.0, 1.0
        return self._obs(), {}

    def step(self, action):
        p = float(POS[int(action)])
        to = abs(p - self.pos)
        net = max(p * float(self.r[self.t + 1]) - self.cost * to, -0.99)
        self.value *= 1 + net
        # 보유 후 가격 변동으로 비중 drift(현금 대비)
        g = 1 + float(self.r[self.t + 1])
        self.pos = p * g / (p * g + 1 - p) if p > 0 else 0.0
        self.t += 1
        return self._obs(), float(np.log1p(net)), self.t >= self.end, False, \
            {"value": self.value, "turnover": to, "pos": p}


def stock_data(ticker, start, end):
    d = load(DATA, ext=True, market=MARKET).split(start, end)  # 횡단면 특성은 전체 유니버스 기준으로 계산
    j = d.tickers.index(ticker)
    return d.dates, d.feats[:, j, :], d.rets[:, j]


def model_path(ticker, seed, tag=""):
    return f"rl/models/single{tag}_{ticker}_s{seed}.zip"


def train(a):
    from stable_baselines3 import PPO
    from stable_baselines3.common.vec_env import DummyVecEnv
    from stable_baselines3.common.monitor import Monitor
    _, f, r = stock_data(a.ticker, a.train_start, a.train_end)
    def make(i):
        def g():
            e = SingleStockEnv(f, r, a.cost_bps, episode_len=252, random_start=True)
            e.reset(seed=a.seed + i)
            return Monitor(e)
        return g
    venv = DummyVecEnv([make(i) for i in range(4)])
    m = PPO("MlpPolicy", venv, seed=a.seed, device="cpu", verbose=0, n_steps=256, batch_size=256,
            n_epochs=5, learning_rate=3e-4, ent_coef=0.01, policy_kwargs=dict(net_arch=dict(pi=[64, 64], vf=[64, 64])))
    m.learn(total_timesteps=a.timesteps)
    m.save(model_path(a.ticker, a.seed, a.tag))
    print("saved", model_path(a.ticker, a.seed, a.tag))


def mdd(v):
    return float((v / np.maximum.accumulate(v) - 1).min())


def run(f, r, policy, cost):
    env = SingleStockEnv(f, r, cost)
    obs, _ = env.reset()
    vals, poss, tos, done = [1.0], [], [], False
    while not done:
        obs, _, done, _, info = env.step(policy(obs))
        vals.append(info["value"]); poss.append(info["pos"]); tos.append(info["turnover"])
    return np.array(vals), np.array(poss), np.array(tos)


def evaluate(a):
    from stable_baselines3 import PPO
    import json
    names = {}
    try:
        names = json.load(open("rl/live/universe_kc100.json", encoding="utf-8")).get("names", {})
    except Exception:
        pass
    seeds = [int(s) for s in a.seeds.split(",")]
    tickers = a.tickers.split(",")
    print(f"테스트 {a.test_start} ~ {a.test_end}, 비용 {a.cost_bps}bp, 비중 0/50/100%")
    print(f"{'종목':<14}{'B&H':>9}{'B&H MDD':>9}" + "".join(f"{'s'+str(s):>9}" for s in seeds)
          + f"{'평균':>9}{'MDD평균':>9}{'평균보유':>9}{'거래/년':>8}")
    curves_bh, curves_rl = [], {s: [] for s in seeds}
    for t in tickers:
        _, f, r = stock_data(t, a.test_start, a.test_end)
        bh, _, _ = run(f, r, lambda o: 2, a.cost_bps)
        curves_bh.append(bh)
        cums, mdds, hold, trades = [], [], [], []
        for s in seeds:
            m = PPO.load(model_path(t, s, a.tag), device="cpu")
            v, p, to = run(f, r, lambda o: int(m.predict(o, deterministic=True)[0]), a.cost_bps)
            curves_rl[s].append(v)
            cums.append(v[-1] - 1); mdds.append(mdd(v)); hold.append(p.mean())
            trades.append((to > 0).sum() / (len(to) / 252))
        nm = names.get(t, t)
        print(f"{nm[:8]+'('+t+')':<14}{bh[-1]-1:>9.1%}{mdd(bh):>9.1%}" + "".join(f"{c:>9.1%}" for c in cums)
              + f"{np.mean(cums):>9.1%}{np.mean(mdds):>9.1%}{np.mean(hold):>9.0%}{np.mean(trades):>8.0f}")
    pb = np.mean(curves_bh, axis=0)  # 종목당 1/n 자본, 리밸런스 없음
    pr = {s: np.mean(c, axis=0) for s, c in curves_rl.items()}
    print(f"{'포트(1/n)':<14}{pb[-1]-1:>9.1%}{mdd(pb):>9.1%}" + "".join(f"{pr[s][-1]-1:>9.1%}" for s in seeds)
          + f"{np.mean([pr[s][-1]-1 for s in seeds]):>9.1%}{np.mean([mdd(pr[s]) for s in seeds]):>9.1%}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["train", "eval"])
    ap.add_argument("--ticker")
    ap.add_argument("--tickers")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--seeds", default="0,1,2")
    ap.add_argument("--timesteps", type=int, default=200000)
    ap.add_argument("--cost-bps", type=float, default=11.0)
    ap.add_argument("--train-start", default=TRAIN[0])
    ap.add_argument("--train-end", default=TRAIN[1])
    ap.add_argument("--test-start", default=TEST[0])
    ap.add_argument("--test-end", default=TEST[1])
    ap.add_argument("--tag", default="", help="모델 파일명 접두 구분(예 _y3x -> single_y3x_종목_s0.zip)")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    train(a) if a.cmd == "train" else evaluate(a)


if __name__ == "__main__":
    main()
