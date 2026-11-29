"""단타 + 인버스(2026-11-27): 오를 것 같으면 종목 매수, 내릴 것 같으면 짝지은 인버스 ETF 매수, 당일 청산.
행동 = 인버스 100/50% · 현금 · 종목 50/100%. 인버스 손익은 ETF 실제 5분봉(추적오차 포함), ETF는 거래세 없음.
인버스 데이터: rl/data/minute_inv (collect_minute.OUT을 바꿔 수집). 상장 전 날짜는 인버스 = 현금.
python -m rl.intraday_inv match | train --seed 0 | eval --seeds 0,1,2 [--on train]"""
import argparse, os, sys
import numpy as np
import gymnasium as gym
from gymnasium import spaces
from rl import intraday as I

INV_DIR = "rl/data/minute_inv"
# 단일종목 인버스는 삼성전자/하이닉스뿐, LG엔솔은 2차전지, 나머지는 업종 인버스가 없어 코스피200 인버스
MATCH = {"005930": "0193L0", "000660": "0197X0", "373220": "465350"}
DEFAULT_INV = "114800"
ACTS = [(-1, 1.0), (-1, 0.5), (0, 0.0), (1, 0.5), (1, 1.0)]  # (방향, 비중)
CASH = 2


def load():
    """-> codes, days, bars, ok, inv_rets[S,D,NB], has_inv[S,D], inv_slip[S], inv_bars[S,D,NB,5]"""
    codes, days, bars, ok = I.load_bars()
    I.MIN_DIR, old = INV_DIR, I.MIN_DIR
    icodes, idays, ibars, iok = I.load_bars()
    I.MIN_DIR = old
    S, D = ok.shape
    out = np.full(bars.shape, np.nan)
    di = {d: i for i, d in enumerate(idays)}
    for s, c in enumerate(codes):
        j = icodes.index(MATCH.get(c, DEFAULT_INV))
        for d, day in enumerate(days):
            if day in di: out[s, d] = ibars[j, di[day]]
    has = ~np.isnan(out[:, :, 0, 3]) & ok
    o, cl = out[..., 0], out[..., 3]
    prev = np.concatenate([o[:, :, :1], cl[:, :, :-1]], axis=2)
    r = np.nan_to_num(cl / prev - 1)
    # 편도 슬리피지 = max(2bp, 호가 반틱). ETF 호가단위: 2000원 미만 1원, 이상 5원
    px = np.array([np.nanmedian(cl[s]) for s in range(S)])
    slip = np.maximum(0.0002, np.where(px < 2000, 1, 5) / px / 2)
    return codes, days, bars, ok, r, has, slip, out


class Env(gym.Env):
    def __init__(self, d, pairs, slip=0.0002, random=True, max_entries=99, every=1, long_only=False):
        self.f, self.r, self.ir, self.has, self.islip = d
        self.pairs, self.slip, self.random = pairs, slip, random
        self.max_entries, self.every, self.long_only = max_entries, every, long_only
        self.fb = self.f.shape[-1]
        self.action_space = spaces.Discrete(len(ACTS))
        self.observation_space = spaces.Box(-np.inf, np.inf, (I.W * self.fb + 4,), np.float32)
        self.i = 0

    def _obs(self):
        x = self.f[self.s, self.d, max(0, self.k - I.W + 1):self.k + 1]
        if len(x) < I.W: x = np.concatenate([np.zeros((I.W - len(x), self.fb), np.float32), x])
        extra = [self.side * self.pos, self.k / I.NB, np.log(self.value) * 50, float(self.has[self.s, self.d])]
        return np.concatenate([x.ravel(), extra]).astype(np.float32)

    def reset(self, seed=None, options=None):
        super().reset(seed=seed)
        if self.random:
            self.s, self.d = self.pairs[int(self.np_random.integers(len(self.pairs)))]
        else:
            self.s, self.d = self.pairs[self.i % len(self.pairs)]; self.i += 1
        self.k, self.side, self.pos, self.value, self.act = 0, 0, 0.0, 1.0, CASH
        self.trades, self.entries, self.inv_entries = 0, 0, 0
        return self._obs(), {}

    def _cost(self, side, amount, selling):
        if side > 0: return amount * (I.FEE + self.slip + (I.TAX if selling else 0))
        return amount * (I.FEE + self.islip[self.s])  # ETF: 거래세 없음

    def step(self, action):
        a = int(action)
        side, w = ACTS[a]
        if side < 0 and (self.long_only or not self.has[self.s, self.d]): side, w = 0, 0.0
        cost = 0.0
        if a != self.act:  # 행동이 바뀔 때만 매매
            add = side != 0 and (side != self.side or w > self.pos)
            if add and self.entries >= self.max_entries:  # 매수 횟수 소진: 같은 방향 축소만, 반대 방향은 청산
                side, w = (self.side, min(w, self.pos)) if side == self.side else (0, 0.0)
                add = False
            if self.side and side != self.side:
                cost += self._cost(self.side, self.pos, True); self.trades += 1; self.pos = 0.0
            if side and w != self.pos:
                cost += self._cost(side, abs(w - self.pos), w < self.pos); self.trades += 1
            if add:
                self.entries += 1; self.inv_entries += side < 0
            self.side, self.pos = side, w if side else 0.0
        self.act = a
        v0 = self.value
        for j in range(self.every):
            rets = self.ir if self.side < 0 else self.r
            g = 1 + float(rets[self.s, self.d, self.k + 1])
            p = self.pos
            net = p * (g - 1) - (cost if j == 0 else 0.0)
            self.k += 1
            self.pos = p * g / (p * g + 1 - p) if p > 0 else 0.0
            done = self.k >= I.NB - 1
            if done and self.pos > 0:  # 15:30 강제 청산
                net -= self._cost(self.side, self.pos, True) * (1 + net); self.trades += 1
            self.value *= 1 + net
            if done: break
        info = {"value": self.value, "trades": self.trades, "entries": self.entries, "inv": self.inv_entries}
        return self._obs(), float(np.log(self.value / v0)), done, False, info


def prepare():
    codes, days, bars, ok, ir, has, islip, ibars = load()
    f, r = I.features(bars, ok)
    tr, te, cut = I.split_pairs(ok)
    return codes, days, bars, ok, (f, r, ir, has, islip), tr, te, ibars


def match():
    """짝이 실제로 반대로 움직이는지: 둘 다 있는 날의 5분 수익률 상관/베타(시가 첫 봉 제외)."""
    codes, days, bars, ok, (f, r, ir, has, islip), *_ = prepare()
    for s, c in enumerate(codes):
        m = has[s]
        x, y = r[s][m][:, 1:].ravel(), ir[s][m][:, 1:].ravel()
        dx = np.prod(1 + r[s][m], axis=1) - 1; dy = np.prod(1 + ir[s][m], axis=1) - 1
        print(f"{c} -> {MATCH.get(c, DEFAULT_INV)}  {int(m.sum()):3d}일  5분상관 {np.corrcoef(x, y)[0,1]:+.2f}  "
              f"당일(시가->종가)상관 {np.corrcoef(dx, dy)[0,1]:+.2f}  베타 {np.polyfit(dx, dy, 1)[0]:+.2f}  "
              f"종목 하락일 중 인버스 상승 {np.mean(dy[dx < 0] > 0):.0%}  슬리피지 {islip[s]*1e4:.1f}bp")


def train(a):
    from stable_baselines3 import PPO
    from stable_baselines3.common.vec_env import DummyVecEnv
    from stable_baselines3.common.monitor import Monitor
    codes, days, bars, ok, d, tr, te, _ = prepare()
    def make(i):
        def g():
            e = Env(d, tr, a.slip, max_entries=a.max_entries, every=a.every)
            e.reset(seed=a.seed * 100 + i); return Monitor(e)
        return g
    m = PPO("MlpPolicy", DummyVecEnv([make(i) for i in range(8)]), seed=a.seed, device="cpu", verbose=0, n_steps=512,
            batch_size=512, n_epochs=5, learning_rate=3e-4, ent_coef=0.01, gamma=0.99,
            policy_kwargs=dict(net_arch=dict(pi=[64, 64], vf=[64, 64])))
    m.learn(total_timesteps=a.timesteps)
    out = f"rl/models/inv{a.tag}_s{a.seed}.zip"
    m.save(out); print("saved", out)


def evaluate(a):
    from stable_baselines3 import PPO
    codes, days, bars, ok, d, tr, te, _ = prepare()
    pairs = te if a.on == "test" else tr
    S, tdays = len(codes), sorted({x for _, x in pairs})
    fb = d[0].shape[-1]
    last = (I.W - 1) * fb  # 마지막 봉 특성: +1 시가대비

    def trend(sides):  # 10:00~10:20에 시가대비 +-1%면 그 방향 하루 1회 진입 후 보유
        def p(o):
            if o[-4] > 0: return 4
            if o[-4] < 0: return 0
            if 0.13 <= o[-3] < 0.2:
                if o[last + 1] > 0.2 and 1 in sides: return 4
                if o[last + 1] < -0.2 and -1 in sides and o[-1] > 0: return 0
            return CASH
        return p
    pols = {"현금": (lambda o: CASH, {}), "09:05종목-종가": (lambda o: 4, {}), "09:05인버스-종가": (lambda o: 0, {}),
            "추세:롱만": (trend({1}), {}), "추세:인버스만": (trend({-1}), {}), "추세:양방향": (trend({1, -1}), {})}
    for s in [int(x) for x in a.seeds.split(",")]:
        p = f"rl/models/inv{a.tag}_s{s}.zip"
        if not os.path.exists(p): continue
        m = PPO.load(p, device="cpu")
        pol = lambda o, m=m: int(m.predict(o, deterministic=True)[0])
        kw = dict(max_entries=a.max_entries, every=a.every)
        pols[f"PPO s{s}"] = (pol, kw)
        pols[f"PPO s{s} 인버스차단"] = (pol, dict(kw, long_only=True))

    print(f"{a.on} {str(days[tdays[0]])[:10]}~{str(days[tdays[-1]])[:10]}, {len(tdays)}일, {S}종목, tag={a.tag or '-'}")
    print(f"{'정책':<20}{'누적':>9}{'MDD':>9}{'거래/일':>8}{'매수/일':>8}{'그중인버스':>9}{'승률(일)':>9}")
    for n, (pol, kw) in pols.items():
        env = Env(d, pairs, a.slip, random=False, **kw)
        res = {}
        for _ in pairs:
            obs, _ = env.reset(); done = False
            while not done:
                obs, _, done, _, info = env.step(pol(obs))
            res[(env.s, env.d)] = info
        daily = np.array([np.mean([res[(s, x)]["value"] - 1 for s in range(S) if (s, x) in res]) for x in tdays])
        v = np.cumprod(1 + daily)
        avg = lambda k: np.mean([x[k] for x in res.values()])
        print(f"{n:<20}{v[-1]-1:>9.2%}{(v/np.maximum.accumulate(v)-1).min():>9.2%}{avg('trades'):>8.1f}"
              f"{avg('entries'):>8.1f}{avg('inv'):>9.1f}{np.mean(daily > 0):>9.0%}")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["match", "train", "eval"])
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--seeds", default="0,1,2")
    ap.add_argument("--timesteps", type=int, default=500000)
    ap.add_argument("--slip", type=float, default=0.0002)
    ap.add_argument("--on", choices=["test", "train"], default="test")
    ap.add_argument("--tag", default="")
    ap.add_argument("--max-entries", type=int, default=99)
    ap.add_argument("--every", type=int, default=1)
    ap.add_argument("--fee", type=float, default=I.FEE)
    ap.add_argument("--tax", type=float, default=I.TAX)
    a = ap.parse_args()
    I.FEE, I.TAX = a.fee, a.tax
    {"match": lambda: match(), "train": lambda: train(a), "eval": lambda: evaluate(a)}[a.cmd]()


if __name__ == "__main__":
    main()
