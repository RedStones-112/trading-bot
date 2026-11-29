"""분봉 방향 맞히기 RL(2026-11-27): 보상 = 앞으로 h봉(당일 안) 방향 적중 +1 / 오답 -1 (수익률 크기·비용 무관).
행동이 다음 상태에 영향이 없어 gamma=0(사실상 contextual bandit). 매매 평가는 P(상승)>=c 종목, <=1-c 인버스, 그 외 현금.
python -m rl.intraday_dir train --h 6 --seed 0 | acc --h 6 | trade --h 6 --conf 0.5,0.55,0.6 [--on train]
(h=77은 장마감까지. acc는 인버스 데이터 불필요)"""
import argparse, os, sys
import numpy as np
import gymnasium as gym
from gymnasium import spaces
from rl import intraday as I


def data():
    codes, days, bars, ok = I.load_bars()
    f, r = I.features(bars, ok)
    tr, te, _ = I.split_pairs(ok)
    return codes, days, f, r, tr, te


def future(r, h):
    """[S,D,NB]: 봉 k 종가 -> 봉 min(k+h, 마지막) 종가 수익률"""
    c = np.cumprod(1 + r, axis=2)
    end = np.minimum(np.arange(I.NB) + h, I.NB - 1)
    return c[..., end] / c - 1


def obs_at(f, s, d, k, has):
    x = f[s, d, max(0, k - I.W + 1):k + 1]
    if len(x) < I.W: x = np.concatenate([np.zeros((I.W - len(x), f.shape[-1]), np.float32), x])
    return np.concatenate([x.ravel(), [k / I.NB, has]]).astype(np.float32)


class DirEnv(gym.Env):
    def __init__(self, f, fut, pairs):
        self.f, self.fut, self.pairs = f, fut, pairs
        self.action_space = spaces.Discrete(2)  # 0 내림, 1 오름
        self.observation_space = spaces.Box(-np.inf, np.inf, (I.W * f.shape[-1] + 2,), np.float32)

    def reset(self, seed=None, options=None):
        super().reset(seed=seed)
        self.s, self.d = self.pairs[int(self.np_random.integers(len(self.pairs)))]
        self.k = 0
        return obs_at(self.f, self.s, self.d, 0, 1.0), {}

    def step(self, a):
        y = np.sign(self.fut[self.s, self.d, self.k])
        reward = float(y if a == 1 else -y)  # 보합은 0
        self.k += 1
        return obs_at(self.f, self.s, self.d, self.k, 1.0), reward, self.k >= I.NB - 1, False, {}


def path(h, seed): return f"rl/models/dir{h}_s{seed}.zip"


def train(a):
    import torch
    from stable_baselines3 import PPO
    from stable_baselines3.common.vec_env import DummyVecEnv
    torch.set_num_threads(1)
    codes, days, f, r, tr, te = data()
    fut = future(r, a.h)
    def make(i):
        def g():
            e = DirEnv(f, fut, tr); e.reset(seed=a.seed * 100 + i); return e
        return g
    m = PPO("MlpPolicy", DummyVecEnv([make(i) for i in range(8)]), seed=a.seed, device="cpu", verbose=0, n_steps=512,
            batch_size=512, n_epochs=5, learning_rate=3e-4, ent_coef=0.01, gamma=0.0,
            policy_kwargs=dict(net_arch=dict(pi=[64, 64], vf=[64, 64])))
    m.learn(total_timesteps=a.timesteps)
    m.save(path(a.h, a.seed)); print("saved", path(a.h, a.seed))


def p_up(m, X):
    import torch
    with torch.no_grad():
        return m.policy.get_distribution(torch.as_tensor(X)).distribution.probs[:, 1].numpy()


def acc(a):
    from stable_baselines3 import PPO
    codes, days, f, r, tr, te = data()
    fut = future(r, a.h)
    models = {s: PPO.load(path(a.h, s), device="cpu") for s in a.seeds if os.path.exists(path(a.h, s))}
    print(f"h={a.h} 방향 적중률(보합 제외)")
    for name, pairs in (("학습", tr), ("테스트", te)):
        idx = [(s, d, k) for s, d in pairs for k in range(I.NB - 1)]
        X = np.stack([obs_at(f, s, d, k, 1.0) for s, d, k in idx])
        y = np.array([fut[i] for i in idx]); m = y != 0; up = y > 0
        mom = np.array([f[s, d, k, 1] > 0 for s, d, k in idx])  # 시가 대비 상승 중이면 오름
        hit = lambda p: np.mean(p[m] == up[m])
        print(f" {name} n={m.sum()}  항상오름 {hit(np.ones(len(y), bool)):.2%}  항상내림 {hit(np.zeros(len(y), bool)):.2%}  "
              f"추세추종 {hit(mom):.2%}  추세반대 {hit(~mom):.2%}")
        for s, mm in models.items():
            p = p_up(mm, X)
            line = f"   PPO s{s} 전체 {hit(p > 0.5):.2%}"
            for c in (0.55, 0.6, 0.7):
                sel = m & (np.maximum(p, 1 - p) >= c)
                line += f" | 확신>={c}: " + (f"{np.mean((p > 0.5)[sel] == up[sel]):.2%} ({sel.sum() / m.sum():.0%})" if sel.sum() else "없음")
            print(line)


def trade(a):
    from stable_baselines3 import PPO
    from rl import intraday_inv as V
    codes, days, bars, ok, d, tr, te, _ = V.prepare()
    pairs = te if a.on == "test" else tr
    S, tdays, every = len(codes), sorted({x for _, x in pairs}), min(a.h, I.NB - 1)
    print(f"h={a.h} 매매 시뮬({a.on}, {len(tdays)}일, 실제 비용, {every}봉마다 결정)")
    for s in a.seeds:
        if not os.path.exists(path(a.h, s)): continue
        m = PPO.load(path(a.h, s), device="cpu")
        for c in [float(x) for x in a.conf.split(",")]:
            for long_only in (False, True):
                env = V.Env(d, pairs, random=False, every=every, long_only=long_only)
                res = {}
                for _ in pairs:
                    obs, _ = env.reset(); done = False
                    while not done:
                        p = p_up(m, np.concatenate([obs[:-4], [obs[-3], obs[-1]]]).astype(np.float32)[None])[0]
                        act = 4 if p >= c else 0 if p <= 1 - c else V.CASH
                        obs, _, done, _, info = env.step(act)
                    res[(env.s, env.d)] = info
                daily = np.array([np.mean([res[(i, x)]["value"] - 1 for i in range(S) if (i, x) in res]) for x in tdays])
                print(f" s{s} c{c:g} {'롱만  ' if long_only else '인버스'} 누적 {np.prod(1 + daily) - 1:>8.2%}  "
                      f"거래/일 {np.mean([x['trades'] for x in res.values()]):.1f}  승률(일) {np.mean(daily > 0):.0%}")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["train", "acc", "trade"])
    ap.add_argument("--h", type=int, default=6, help="예측 거리(5분봉 수), 77=장마감까지")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--seeds", type=lambda s: [int(x) for x in s.split(",")], default=[0, 1, 2])
    ap.add_argument("--timesteps", type=int, default=500000)
    ap.add_argument("--conf", default="0.5,0.55,0.6")
    ap.add_argument("--on", choices=["test", "train"], default="test")
    a = ap.parse_args()
    {"train": train, "acc": acc, "trade": trade}[a.cmd](a)


if __name__ == "__main__":
    main()
